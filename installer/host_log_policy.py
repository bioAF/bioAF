"""The one definition of what a bioAF host's managed log collector may export, and its two native renderings.

Both managed collectors (the GCE Ops Agent, and AWS for Fluent Bit on EC2) admit a record only from this
installation's own Compose services, decided from Docker's trusted log metadata (the container's Compose labels
and the installation marker label, passed by the logging driver's ``labels`` option), never from the text.
For an admitted record they keep the service, the stream, the time and, where it is proved, the severity:

- the backend's stdout carries the application's sanitized JSON records (``app.logging_config.JsonFormatter``);
  a line in exactly that shape is exported as the record's own fields;
- for every other service and stream only a recognized safe event is added (a startup or shutdown, a request's
  method and status); any other body is withheld. Raw request targets, query strings, headers, SQL or scientific
  content never leave the host through a fallback.

``render`` produces each collector's native configuration from these definitions; the committed files
(``docker/ops-agent-config.yaml``, ``docker/fluent-bit-host.conf``, ``docker/fluent-bit-host.lua`` and the two
Compose logging overrides) are its output, checked by ``backend/tests/test_host_log_policy.py``. Placeholders
``@BIOAF_LOG_INSTALLATION@`` (and on EC2 ``@AWS_REGION@``, ``@LOG_GROUP@``) are substituted by ``./bioaf`` from
verified host identity. Runs on the host's Python (3.10+), standard library only.

    python3 installer/host_log_policy.py write [--check]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VERSION = 3
PROJECT = (
    "docker"  # Compose's project name for docker/docker-compose.yml (its directory)
)
SERVICES = ("db", "backend-init", "backend", "notebook-gateway", "frontend", "nginx")
INSTALLATION_PLACEHOLDER = "@BIOAF_LOG_INSTALLATION@"

# Docker log metadata the drivers pass (their `labels` option); never environment variables.
LABEL_INSTALLATION = "io.bioaf.installation"
LABEL_PROJECT = "com.docker.compose.project"
LABEL_SERVICE = "com.docker.compose.service"
LABEL_ONEOFF = "com.docker.compose.oneoff"
LOG_LABELS = (LABEL_INSTALLATION, LABEL_PROJECT, LABEL_SERVICE, LABEL_ONEOFF)
# Docker's two in-memory buffers on EC2, both per container (sized together against HOST_LOG_MEMORY_BUDGET): the
# non-blocking delivery ring buffer in bytes (go-units: "4m" is 4,000,000 bytes) and the fluentd driver's buffer
# in events, each at most one Docker log line (Docker splits longer output at 16 KiB). Past either, new lines are
# dropped, never blocking a service.
RING_BUFFER = "4m"
RING_BUFFER_BYTES = 4_000_000
FLUENTD_BUFFER_EVENTS = 1024
DOCKER_LINE_BYTES = 16 * 1024
HOST_LOG_MEMORY_BUDGET = 128 * 1024 * 1024
# The Docker logging driver each host's Compose override selects; ./bioaf checks running containers against it.
DRIVERS = {"gce": "json-file", "ec2": "fluentd"}

# The backend's stdout record: exactly JsonFormatter's schema, read from its one definition
# (backend/app/log_record_schema.json, which the formatter reads too; review round 2, finding 10). Keys in its order,
# the first ``required`` always present; every value a JSON string except fields, an object nested at most
# FIELDS_DEPTH levels. Any other key, type, order, a duplicate key or deeper nesting is not an application record:
# its body is withheld. Rendered as the reference check below, the Ops Agent's regex and the EC2 Lua check.
_SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "backend" / "app" / "log_record_schema.json").read_text())
SEVERITIES = tuple(_SCHEMA["severities"])
# The collector's one definition (review round 3, finding 7), shared with the EKS collector and ./bioaf.
_COLLECTOR = json.loads((Path(__file__).resolve().parents[1] / "backend" / "app" / "log_collector.json").read_text())
COLLECTOR_IMAGE = _COLLECTOR["image"]
COLLECTOR_OUTPUT = _COLLECTOR["output"]
APP_KEYS = tuple(_SCHEMA["keys"])
APP_REQUIRED = APP_KEYS[: _SCHEMA["required"]]
APP_FIELDS = _SCHEMA["fields"]
APP_OPTIONAL_STRINGS = tuple(k for k in APP_KEYS[_SCHEMA["required"] :] if k != APP_FIELDS)
FIELDS_DEPTH = int(_SCHEMA["fields_depth"])
SEVERITIES_ALT = "(?:" + "|".join(SEVERITIES) + ")"
LOGGER_PATTERN = _SCHEMA["logger_pattern"]


def app_record_regex(*, posix: bool) -> str:
    """The schema as one full-line regex (RE2 and Python syntax; ``posix`` for the agent's whitespace class)."""
    ws = "[[:space:]]*" if posix else r"[ \t\n\r]*"
    string = r'"(?:[^"\\\x00-\x1f]|\\["\\/bfnrt]|\\u[0-9a-fA-F]{4})*"'
    number = r"-?(?:0|[1-9][0-9]*)(?:[.][0-9]+)?(?:[eE][-+]?[0-9]+)?"
    scalar = f"(?:{string}|{number}|true|false|null)"

    def obj(inner: str) -> str:
        member = f"{string}{ws}:{ws}{inner}"
        return f"[{{]{ws}(?:{member}(?:{ws},{ws}{member})*)?{ws}[}}]"

    def arr(inner: str) -> str:
        return rf"\[{ws}(?:{inner}(?:{ws},{ws}{inner})*)?{ws}\]"

    value = scalar
    for _ in range(FIELDS_DEPTH - 1):
        value = f"(?:{scalar}|{obj(value)}|{arr(value)})"
    fields = obj(value)

    def key(name: str, val: str) -> str:
        return f'"{name}"{ws}:{ws}{val}'

    head = f"{ws},{ws}".join(
        [
            key("time", string),
            key("severity", f'"{SEVERITIES_ALT}"'),
            key("logger", f'"{LOGGER_PATTERN}"'),
            key("message", string),
        ]
    )
    tail = "".join(
        f"(?:{ws},{ws}{key(name, string)})?" for name in APP_OPTIONAL_STRINGS
    )
    tail += f"(?:{ws},{ws}{key(APP_FIELDS, fields)})?"
    return f"^{ws}[{{]{ws}{head}{tail}{ws}[}}]{ws}$"


_APP_RECORD_PY = re.compile(app_record_regex(posix=False))


def _depth(value) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


def application_record(text: str) -> dict | None:
    """The decoded application record when ``text`` is exactly JsonFormatter's schema, else None."""
    if not _APP_RECORD_PY.match(text):
        return None

    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    try:
        record = json.loads(text, object_pairs_hook=pairs)
    except ValueError:
        return None
    return record if _depth(record.get(APP_FIELDS, {})) <= FIELDS_DEPTH else None


def is_application_record(text: str) -> bool:
    return application_record(text) is not None


# Recognized events: (service, stream, event, literal phrases). A line containing a phrase is that event; only the
# event name is exported, never the line.
UVICORN_STARTUP = (
    "Started server process",
    "Waiting for application startup.",
    "Application startup complete.",
)
UVICORN_SHUTDOWN = (
    "Shutting down",
    "Waiting for application shutdown.",
    "Application shutdown complete.",
)
EVENTS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("backend", "stderr", "startup", UVICORN_STARTUP),
    ("backend", "stderr", "shutdown", UVICORN_SHUTDOWN),
    ("notebook-gateway", "stderr", "startup", UVICORN_STARTUP),
    ("notebook-gateway", "stderr", "shutdown", UVICORN_SHUTDOWN),
    ("db", "stderr", "startup", ("database system is ready to accept connections",)),
    ("db", "stdout", "startup", ("database system is ready to accept connections",)),
    ("db", "stderr", "shutdown", ("database system is shut down",)),
    ("frontend", "stdout", "startup", ("Ready in",)),
    ("backend-init", "stdout", "maintenance_complete", ("backend-init: prepared",)),
    ("backend-init", "stderr", "maintenance_failed", ("backend-init: ",)),
)

# Request lines: only the method and the status are exported (never the target). nginx writes its access log to
# stdout; the gateway's Uvicorn access log goes to stdout as well.
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
HTTP_SERVICES = (("nginx", "stdout"), ("notebook-gateway", "stdout"))
HTTP_REQUEST = (
    r'"(?P<method>'
    + "|".join(HTTP_METHODS)
    + r') [^" ]+ HTTP/[0-9.]+" (?P<status>[1-5][0-9][0-9])'
)


# --- the reference semantics (what both renderings must do) -----------------------------------------------


def admit(labels: dict[str, str], installation: str) -> bool:
    return (
        labels.get(LABEL_INSTALLATION) == installation
        and labels.get(LABEL_PROJECT) == PROJECT
        and labels.get(LABEL_ONEOFF) == "False"
        and labels.get(LABEL_SERVICE) in SERVICES
    )


def project(service: str, stream: str, line: str) -> dict:
    """The exported fields for an admitted line (without time, which both collectors take from the envelope)."""
    out: dict = {"service": service, "stream": stream}
    text = line.rstrip("\n")
    record = (
        application_record(text)
        if service == "backend" and stream == "stdout"
        else None
    )
    if isinstance(record, dict):
        out.update({key: value for key, value in record.items() if key != "time"})
        return out
    if service == "backend" and stream == "stdout":
        return out
    for svc, strm, event, phrases in EVENTS:
        if svc == service and strm == stream and any(p in text for p in phrases):
            out["event"] = event
            return out
    if (service, stream) in HTTP_SERVICES:
        match = re.search(HTTP_REQUEST, text)
        if match:
            out.update(
                event="request",
                method=match.group("method"),
                status=int(match.group("status")),
            )
    return out


# --- the Ops Agent rendering (GCE) -------------------------------------------------------------------------


def _q(value: str) -> str:
    return json.dumps(value)


def _qre(regex: str) -> str:
    """A regex as a filter string literal. The agent's filter grammar passes backslash sequences to the regex
    unchanged and only needs the quote escaped (checked against the 2.76 engine's generated OTel config)."""
    return '"' + regex.replace('"', '\\"') + '"'


def _oa_field(label: str) -> str:
    return f"jsonPayload.attrs.{_q(label)}"


def _oa_is(field: str, value: str) -> str:
    """Case-sensitive exact match (the agent's ``=`` compares without regard to case)."""
    return f"{field} =~ {_qre('^' + _lit(value) + '$')}"


def _oa_in(service: str, stream: str, *, envelope: bool = False) -> str:
    field = _oa_field(LABEL_SERVICE) if envelope else "jsonPayload.service"
    return f"{_oa_is(field, service)} AND {_oa_is('jsonPayload.stream', stream)}"


def _lit(text: str) -> str:
    """A regex matching ``text`` literally, with no backslashes (bracket classes for every other character)."""
    if any(c in text for c in "]\\^"):
        raise ValueError(f"unsupported character in {text!r}")
    return "".join(c if c.isalnum() else f"[{c}]" for c in text)


def _re_alt(phrases: tuple[str, ...]) -> str:
    return "|".join(_lit(p) for p in phrases)


# In the agent's processors an ``omit_if`` deletes its output field whenever the condition holds, also a value an
# earlier processor set; so every rule writes its own field and later processors only copy present values.
_ALWAYS = "'jsonPayload.service =~ \".*\"'"


def render_ops_agent() -> str:
    services = "^(" + "|".join(SERVICES) + ")$"
    admitted = (
        # The placeholder is replaced by ./bioaf with a verified installation (only [a-z0-9-]).
        f"{_oa_field(LABEL_INSTALLATION)} =~ {_qre('^' + INSTALLATION_PLACEHOLDER + '$')}"
        f" AND {_oa_is(_oa_field(LABEL_PROJECT), PROJECT)}"
        f" AND {_oa_is(_oa_field(LABEL_ONEOFF), 'False')}"
        f" AND {_oa_field(LABEL_SERVICE)} =~ {_qre(services)}"
    )
    app_scope = _oa_in("backend", "stdout", envelope=True)
    lines = [
        "# Google Cloud Ops Agent: bioAF host log collection (managed by ./bioaf; schema v3)",
        "#",
        "# Generated by installer/host_log_policy.py; do not edit by hand. Reads Docker's JSON log files, admits only",
        "# this installation's Compose services (the labels Docker records with each line), and exports the backend's",
        "# sanitized application records plus recognized safe events for the other services. Every other body is",
        "# withheld. Merges with the agent's built-in defaults (syslog, host metrics), which keep working.",
        "#",
        "# ./bioaf setup, start and update install this file on GCE and replace only a previously shipped version or",
        "# an unedited managed copy. To keep your own config instead, add the line",
        "#   # bioaf-managed: operator",
        "# to it.",
        "",
        "logging:",
        "  receivers:",
        "    docker_logs:",
        "      type: files",
        "      include_paths:",
        "        - /var/lib/docker/containers/*/*.log",
        "  processors:",
        "    parse_docker_json:",
        "      type: parse_json",
        "      time_key: time",
        '      time_format: "%Y-%m-%dT%H:%M:%S.%LZ"',
        "    bioaf_admit:",
        "      type: exclude_logs",
        "      match_any:",
        f"        - {_q('NOT (' + admitted + ')')}",
        "    bioaf_candidate_app:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.bioaf_app:",
        "          copy_from: jsonPayload.log",
        f"          omit_if: {_q('NOT (' + app_scope + ')')}",
        "    bioaf_candidate_text:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.bioaf_text:",
        "          copy_from: jsonPayload.log",
        f"          omit_if: {_q(app_scope)}",
        "    bioaf_candidates:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.service:",
        f"          copy_from: {_oa_field(LABEL_SERVICE)}",
        '        labels."bioaf/service":',
        f"          copy_from: {_oa_field(LABEL_SERVICE)}",
        "    bioaf_drop_envelope:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.log:",
        f"          omit_if: {_ALWAYS}",
        "        jsonPayload.attrs:",
        f"          omit_if: {_ALWAYS}",
        "    bioaf_application_shape:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.bioaf_app:",
        f"          omit_if: {_q('NOT jsonPayload.bioaf_app =~ ' + _qre(app_record_regex(posix=True)))}",
        "    bioaf_application:",
        "      type: parse_json",
        "      field: jsonPayload.bioaf_app",
        "      time_key: time",
        '      time_format: "%Y-%m-%dT%H:%M:%S.%LZ"',
    ]
    names = [
        "parse_docker_json",
        "bioaf_admit",
        "bioaf_candidate_app",
        "bioaf_candidate_text",
        "bioaf_candidates",
        "bioaf_drop_envelope",
        "bioaf_application_shape",
        "bioaf_application",
    ]
    rule_fields: list[str] = []
    for index, (service, stream, event, phrases) in enumerate(EVENTS):
        field = f"jsonPayload.bioaf_event_{index}"
        rule_fields.append(field)
        match = (
            _oa_in(service, stream)
            + " AND jsonPayload.bioaf_text =~ "
            + _qre(_re_alt(phrases))
        )
        lines += [
            f"    bioaf_rule_{index}:",
            "      type: modify_fields",
            "      fields:",
            f"        {field}:",
            f"          static_value: {_q(event)}",
            f"          omit_if: {_q('NOT (' + match + ')')}",
        ]
        names.append(f"bioaf_rule_{index}")
    for index, (service, stream) in enumerate(HTTP_SERVICES):
        lines += [
            f"    bioaf_request_scope_{index}:",
            "      type: modify_fields",
            "      fields:",
            f"        jsonPayload.bioaf_request_{index}:",
            "          copy_from: jsonPayload.bioaf_text",
            f"          omit_if: {_q('NOT (' + _oa_in(service, stream) + ')')}",
        ]
        names.append(f"bioaf_request_scope_{index}")
    for index, _ in enumerate(HTTP_SERVICES):
        name = f"bioaf_request_{index}"
        lines += [
            f"    {name}:",
            "      type: parse_regex",
            f"      field: jsonPayload.bioaf_request_{index}",
            f"      regex: {_q(HTTP_REQUEST.replace('(?P<', '(?<'))}",
        ]
        names.append(name)
    lines += [
        "    bioaf_request_event:",
        "      type: modify_fields",
        "      fields:",
        "        jsonPayload.bioaf_event_request:",
        '          static_value: "request"',
        "          omit_if: 'NOT jsonPayload.method =~ \".*\"'",
        "        jsonPayload.status:",
        "          type: integer",
    ]
    names.append("bioaf_request_event")
    for index, field in enumerate([*rule_fields, "jsonPayload.bioaf_event_request"]):
        name = f"bioaf_event_{index}"
        lines += [
            f"    {name}:",
            "      type: modify_fields",
            "      fields:",
            "        jsonPayload.event:",
            f"          copy_from: {field}",
        ]
        names.append(name)
    cleanup = [
        "jsonPayload.bioaf_text",
        "jsonPayload.bioaf_app",
        *rule_fields,
        "jsonPayload.bioaf_event_request",
    ]
    cleanup += [f"jsonPayload.bioaf_request_{i}" for i, _ in enumerate(HTTP_SERVICES)]
    lines += [
        "    bioaf_finish:",
        "      type: modify_fields",
        "      fields:",
        "        severity:",
        "          copy_from: jsonPayload.severity",
    ]
    for field in cleanup:
        lines += [f"        {field}:", f"          omit_if: {_ALWAYS}"]
    names.append("bioaf_finish")
    lines += [
        "  service:",
        "    pipelines:",
        "      docker:",
        "        receivers:",
        "          - docker_logs",
        "        processors:",
    ]
    lines += [f"          - {name}" for name in names]
    return "\n".join(lines) + "\n"


# --- the Fluent Bit rendering (EC2) ------------------------------------------------------------------------


def _lua_str(value: str) -> str:
    return json.dumps(value)


_LUA_APPLICATION = r"""-- A strict JSON decoder for the backend's own record (one object per line, ASCII, as JsonFormatter writes it).
-- Decoding here, not with a parser filter, keeps the record's keys apart from Docker's trusted metadata.
-- JSON null has no Lua value: a null inside "fields" is dropped.
local KIND = setmetatable({}, {__mode = "k"})
local KEYS = setmetatable({}, {__mode = "k"})
local FIELDS_DEPTH = @FIELDS_DEPTH@

local function decode(text)
  local pos = 1
  local value
  local function ws() pos = string.find(text, "[^ \t\r\n]", pos) or (#text + 1) end
  local function str()
    local out, i = {}, pos + 1
    while true do
      local c = string.sub(text, i, i)
      if c == "" then error("eof") end
      if c == '"' then pos = i + 1; return table.concat(out) end
      if c == "\\" then
        local e = string.sub(text, i + 1, i + 1)
        local map = {['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t"}
        if map[e] then out[#out + 1] = map[e]; i = i + 2
        elseif e == "u" then
          local cp = tonumber(string.sub(text, i + 2, i + 5), 16)
          if not cp then error("escape") end
          i = i + 6
          if cp >= 0xD800 and cp <= 0xDBFF and string.sub(text, i, i + 1) == "\\u" then
            local lo = tonumber(string.sub(text, i + 2, i + 5), 16)
            if lo and lo >= 0xDC00 and lo <= 0xDFFF then cp = 0x10000 + (cp - 0xD800) * 1024 + (lo - 0xDC00); i = i + 6 end
          end
          if cp < 0x80 then out[#out + 1] = string.char(cp)
          elseif cp < 0x800 then out[#out + 1] = string.char(0xC0 + math.floor(cp / 64), 0x80 + cp % 64)
          elseif cp < 0x10000 then
            out[#out + 1] = string.char(0xE0 + math.floor(cp / 4096), 0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
          else
            out[#out + 1] = string.char(0xF0 + math.floor(cp / 262144), 0x80 + math.floor(cp / 4096) % 64,
              0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
          end
        else error("escape") end
      elseif string.byte(c) < 32 then error("control")
      else out[#out + 1] = c; i = i + 1 end
    end
  end
  function value()
    ws()
    local c = string.sub(text, pos, pos)
    if c == "{" then
      local obj, keys = {}, {}
      KIND[obj] = "object"; KEYS[obj] = keys
      pos = pos + 1; ws()
      if string.sub(text, pos, pos) == "}" then pos = pos + 1; return obj end
      while true do
        ws()
        if string.sub(text, pos, pos) ~= '"' then error("key") end
        local k = str(); ws()
        if KEYS[obj] and obj[k] ~= nil then error("duplicate") end
        for _, seen in ipairs(keys) do if seen == k then error("duplicate") end end
        keys[#keys + 1] = k
        if string.sub(text, pos, pos) ~= ":" then error("colon") end
        pos = pos + 1
        obj[k] = value(); ws()
        local d = string.sub(text, pos, pos)
        pos = pos + 1
        if d == "}" then return obj end
        if d ~= "," then error("object") end
      end
    elseif c == "[" then
      local arr = {}
      KIND[arr] = "array"
      pos = pos + 1; ws()
      if string.sub(text, pos, pos) == "]" then pos = pos + 1; return arr end
      while true do
        arr[#arr + 1] = value(); ws()
        local d = string.sub(text, pos, pos)
        pos = pos + 1
        if d == "]" then return arr end
        if d ~= "," then error("array") end
      end
    elseif c == '"' then return str()
    elseif string.sub(text, pos, pos + 3) == "true" then pos = pos + 4; return true
    elseif string.sub(text, pos, pos + 4) == "false" then pos = pos + 5; return false
    elseif string.sub(text, pos, pos + 3) == "null" then pos = pos + 4; return nil
    else
      local s, e = string.find(text, "^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
      if not s then error("value") end
      pos = e + 1
      return tonumber(string.sub(text, s, e))
    end
  end
  local ok, result = pcall(value)
  if not ok then return nil end
  ws()
  if pos <= #text then return nil end
  return result
end

-- Exactly JsonFormatter's schema (installer/host_log_policy.py APP_KEYS): keys in order, the first four required,
-- strings except fields, an object nested at most FIELDS_DEPTH levels; anything else withholds the body.
local ORDER = @ORDER@
local REQUIRED = @REQUIRED@

local function depth(v)
  if type(v) ~= "table" then return 0 end
  local deepest = 0
  for _, item in pairs(v) do
    local d = depth(item)
    if d > deepest then deepest = d end
  end
  return 1 + deepest
end

local function application(text, out)
  local app = decode(text)
  if type(app) ~= "table" or KIND[app] ~= "object" then return false end
  local keys = KEYS[app]
  if #keys < REQUIRED then return false end
  local position = 1
  for index, key in ipairs(keys) do
    if index <= REQUIRED then
      if key ~= ORDER[index] then return false end
      position = index + 1
    else
      while ORDER[position] ~= nil and ORDER[position] ~= key do position = position + 1 end
      if ORDER[position] == nil then return false end
      position = position + 1
    end
  end
  for _, key in ipairs(keys) do
    local v = app[key]
    if key == "fields" then
      if type(v) ~= "table" or KIND[v] ~= "object" or depth(v) > FIELDS_DEPTH then return false end
    elseif type(v) ~= "string" then
      return false
    end
  end
  if not SEVERITIES[app["severity"]] then return false end
  local logger = app["logger"]
  if not (logger == "bioaf" or string.find(logger, "^bioaf%.[%w_.]+$")) then return false end
  for _, key in ipairs(keys) do
    if key ~= "time" then out[key] = app[key] end
  end
  return true
end

"""


def _lua_application() -> str:
    """The Lua decoder and schema check, with the schema's order, required count and depth rendered in."""
    order = "{" + ", ".join(json.dumps(key) for key in APP_KEYS) + "}"
    return (
        _LUA_APPLICATION.replace("@FIELDS_DEPTH@", str(FIELDS_DEPTH))
        .replace("@ORDER@", order)
        .replace("@REQUIRED@", str(len(APP_REQUIRED)))
    )


def render_fluent_bit_lua() -> str:
    services = ", ".join(f"[{_lua_str(s)}] = true" for s in SERVICES)
    severities = ", ".join(f"[{_lua_str(s)}] = true" for s in SEVERITIES)
    methods = ", ".join(f"[{_lua_str(m)}] = true" for m in HTTP_METHODS)
    events = ",\n".join(
        "  {"
        + ", ".join(
            [
                _lua_str(svc),
                _lua_str(strm),
                _lua_str(ev),
                "{" + ", ".join(_lua_str(p) for p in ph) + "}",
            ]
        )
        + "}"
        for svc, strm, ev, ph in EVENTS
    )
    http = ", ".join(
        "[" + _lua_str(f"{svc}/{strm}") + "] = true" for svc, strm in HTTP_SERVICES
    )
    return f"""-- AWS for Fluent Bit: bioAF host log policy (managed by ./bioaf; schema v{VERSION})
-- Generated by installer/host_log_policy.py; do not edit by hand. Admits only this installation's Compose
-- services (the labels Docker's fluentd driver sends with each record) and exports the backend's sanitized
-- application records plus recognized safe events for the other services. Every other body is withheld.

local INSTALLATION = "{INSTALLATION_PLACEHOLDER}"
local PROJECT = {_lua_str(PROJECT)}
local SERVICES = {{{services}}}
local SEVERITIES = {{{severities}}}
local METHODS = {{{methods}}}
local HTTP = {{{http}}}
local EVENTS = {{
{events}
}}

local function plain_find(text, phrase)
  return string.find(text, phrase, 1, true) ~= nil
end

{_lua_application()}function bioaf_project(tag, timestamp, record)
  if record[{_lua_str(LABEL_INSTALLATION)}] ~= INSTALLATION or record[{_lua_str(LABEL_PROJECT)}] ~= PROJECT
    or record[{_lua_str(LABEL_ONEOFF)}] ~= "False" then
    return -1, timestamp, record
  end
  local service = record[{_lua_str(LABEL_SERVICE)}]
  if not SERVICES[service] then return -1, timestamp, record end
  local stream = record["source"]
  if stream ~= "stdout" and stream ~= "stderr" then return -1, timestamp, record end
  local text = record["log"]
  if type(text) ~= "string" then text = "" end
  local out = {{service = service, stream = stream}}
  if service == "backend" and stream == "stdout" then
    application(text, out)
    return 1, timestamp, out
  end
  for _, rule in ipairs(EVENTS) do
    if rule[1] == service and rule[2] == stream then
      for _, phrase in ipairs(rule[4]) do
        if plain_find(text, phrase) then
          out["event"] = rule[3]
          return 1, timestamp, out
        end
      end
    end
  end
  if HTTP[service .. "/" .. stream] then
    local method, status = string.match(text, '"(%u+) [^" ]+ HTTP/[%d%.]+" ([1-5]%d%d)')
    if method ~= nil and METHODS[method] then
      out["event"] = "request"
      out["method"] = method
      out["status"] = tonumber(status)
    end
  end
  return 1, timestamp, out
end
"""


def render_fluent_bit_conf() -> str:
    return f"""# AWS for Fluent Bit: bioAF host log collection on EC2 (managed by ./bioaf; schema v{VERSION})
#
# Generated by installer/host_log_policy.py; do not edit by hand. Docker's fluentd logging driver submits this
# installation's container output over a Unix socket only the daemon and this collector can reach (no TCP listener,
# no Docker socket, no reading of Docker's files). fluent-bit-host.lua admits and projects each record; the result
# is shipped to this installation's application log group with the instance profile's credentials. Retries and
# buffering are bounded; an unreachable CloudWatch Logs loses records rather than blocking any service.

[SERVICE]
    Flush             1
    Log_Level         warn
    Daemon            off
    HTTP_Server       Off
    storage.path      /var/lib/bioaf-log-collector/buffers
    storage.max_chunks_up 64
    storage.backlog.mem_limit 16M

[INPUT]
    Name              forward
    Unix_Path         /run/bioaf-log-collector/forward.sock
    Unix_Perm         0660
    Tag               bioaf.host
    Buffer_Max_Size   1M
    Mem_Buf_Limit     16M
    storage.type      filesystem

[FILTER]
    Name              lua
    Match             bioaf.host
    script            /etc/bioaf-log-collector/fluent-bit-host.lua
    call              bioaf_project
    time_as_table     Off

[OUTPUT]
    Name              cloudwatch_logs
    Match             bioaf.host
    region            @AWS_REGION@
    log_group_name    @LOG_GROUP@
    log_stream_template host.$service
    log_stream_name   host.unknown
    auto_create_group false
    retry_limit       {COLLECTOR_OUTPUT["retry_limit"]}
    workers           {COLLECTOR_OUTPUT["workers"]}
    storage.total_limit_size {COLLECTOR_OUTPUT["storage_total_limit_size"]}
"""


def log_options(driver: str) -> dict[str, str]:
    """The Docker logging options every service's container must carry for ``driver``: the Compose override and
    ./bioaf's check of the running containers (``containers``) read this one definition."""
    labels = ",".join(LOG_LABELS)
    if driver == "json-file":
        return {"labels": labels}
    return {
        "fluentd-address": "unix:///run/bioaf-log-collector/forward.sock",
        "fluentd-async": "true",
        "fluentd-buffer-limit": str(FLUENTD_BUFFER_EVENTS),
        "fluentd-max-retries": "5",
        "mode": "non-blocking",
        "max-buffer-size": RING_BUFFER,
        "tag": "bioaf.host",
        "labels": labels,
    }


def render_compose(driver: str) -> str:
    options = [f'      {key}: "{value}"' for key, value in log_options(driver).items()]
    if driver == "json-file":
        header = "GCE: Docker's json-file driver, read by the Ops Agent"
    else:
        header = "EC2: Docker's fluentd driver, to the host's AWS for Fluent Bit over a Unix socket"
    services = []
    for service in SERVICES:
        services += [
            f"  {service}:",
            "    logging: *bioaf-logging",
            "    labels:",
            f'      {LABEL_INSTALLATION}: "${{BIOAF_LOG_INSTALLATION:?the verified host installation is required}}"',
        ]
    return (
        "\n".join(
            [
                f"# bioAF host log collection, {header} (managed by ./bioaf; schema v{VERSION}).",
                "# Generated by installer/host_log_policy.py; do not edit by hand. Applied only for BIOAF_LOG_DELIVERY=stdout",
                "# on a verified cloud host. Docker records only the labels named below with each line: never the environment.",
                "x-bioaf-logging: &bioaf-logging",
                f"  driver: {driver}",
                "  options:",
                *options,
                "",
                "services:",
                *services,
            ]
        )
        + "\n"
    )


def render_ops_agent_fallback() -> str:
    return "\n".join(
        [
            "# Google Cloud Ops Agent: bioAF safe fallback (managed by ./bioaf; schema v3).",
            "#",
            "# Generated by installer/host_log_policy.py; do not edit by hand. Installed only when this release's config",
            "# could not be activated and the previous one collected more than this release allows (every container's",
            "# raw output). It collects no container output; the agent's built-in defaults (syslog, host metrics) keep",
            "# working. The next ./bioaf start or update installs this release's config again.",
            "",
        ]
    )


def render() -> dict[str, str]:
    return {
        "docker/ops-agent-config.yaml": render_ops_agent(),
        "docker/ops-agent-config-fallback.yaml": render_ops_agent_fallback(),
        "docker/fluent-bit-host.conf": render_fluent_bit_conf(),
        "docker/fluent-bit-host.lua": render_fluent_bit_lua(),
        "docker/docker-compose.logging-gce.yml": render_compose(DRIVERS["gce"]),
        "docker/docker-compose.logging-ec2.yml": render_compose(DRIVERS["ec2"]),
    }


def check_containers(host: str, installation: str, ids: list[str], inspected: str) -> list[str]:
    """What is wrong with the running containers ``ids`` (``docker inspect`` JSON for them): each one missing from
    the inspection, each one whose logging driver or options differ from this policy's, and each one ``admit`` would
    not admit. Empty when every one is as the host collector requires."""
    try:
        objects = json.loads(inspected)
    except ValueError:
        return ["the inspection could not be read"]
    if not isinstance(objects, list):
        return ["the inspection could not be read"]
    driver, options = DRIVERS[host], log_options(DRIVERS[host])
    problems, seen = [], set()
    for obj in objects:
        if not isinstance(obj, dict):
            return ["the inspection could not be read"]
        full = str(obj.get("Id") or "")
        name = str(obj.get("Name") or full[:12]).lstrip("/")
        seen.update(i for i in ids if full.startswith(i))
        log = (obj.get("HostConfig") or {}).get("LogConfig") or {}
        config = log.get("Config") or {}
        labels = (obj.get("Config") or {}).get("Labels") or {}
        # The collectors' own admission decision (review round 3, finding 6): a container they would not admit (no
        # service label, another service, a one-off, another installation or project) is not delivering.
        if (
            log.get("Type") != driver
            or any(config.get(key) != value for key, value in options.items())
            or not admit({str(k): str(v) for k, v in labels.items()}, installation)
        ):
            problems.append(name)
    problems += [f"{i} (not inspected)" for i in ids if i not in seen]
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write")
    write.add_argument(
        "--check", action="store_true", help="fail when a committed file differs"
    )
    binding = sub.add_parser(
        "binding",
        help="print the project, driver and installation label a host's containers need",
    )
    binding.add_argument("host", choices=sorted(DRIVERS))
    containers = sub.add_parser(
        "containers",
        help="check running containers (docker inspect JSON on stdin) against the policy; print what is wrong",
    )
    containers.add_argument("host", choices=sorted(DRIVERS))
    containers.add_argument("installation")
    containers.add_argument("ids", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "binding":
        print(PROJECT, DRIVERS[args.host], LABEL_INSTALLATION)
        return 0
    if args.command == "containers":
        problems = check_containers(args.host, args.installation, args.ids, sys.stdin.read())
        print(" ".join(problems))
        return 1 if problems else 0
    root = Path(__file__).resolve().parents[1]
    stale = []
    for rel, text in render().items():
        path = root / rel
        if args.check:
            if not path.exists() or path.read_text() != text:
                stale.append(rel)
        else:
            path.write_text(text)
    if stale:
        print(
            "Out of date (run python3 installer/host_log_policy.py write): "
            + ", ".join(stale),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
