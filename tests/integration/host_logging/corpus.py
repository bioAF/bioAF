"""The synthetic host log corpus both managed collectors must handle identically, with its expected exports.

Each case is one line a container writes, with the Docker log metadata the logging driver records (Compose labels
and the installation marker). ``expected`` comes from ``installer/host_log_policy.project`` (the reference
semantics), so the fixtures compare each real collector against the one definition. Markers are synthetic.

    python3 corpus.py docker-json DIR INSTALLATION   write Docker json-file logs (GCE) under DIR
    python3 corpus.py forward OUT INSTALLATION       write one msgpack-free JSON line per record (EC2 replay input)
    python3 corpus.py expected INSTALLATION          print the expected exports, one JSON object per line
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

_REPO = Path(os.environ.get("BIOAF_REPO") or Path(__file__).resolve().parents[3])
sys.path.insert(0, str(_REPO / "installer"))

import host_log_policy as policy  # noqa: E402

SECRET = "corpus-secret-marker-5f2a"
FORMATTER_RECORDS = Path(__file__).resolve().parent / "formatter_records.jsonl"
OTHER_INSTALLATION = "gcp-another-installation"


def _app(severity: str, message: str, **extra) -> str:
    record = {
        "time": "2026-12-30T10:00:00.123456Z",
        "severity": severity,
        "logger": "bioaf.services.x",
        "message": message,
    }
    record.update(extra)
    return json.dumps(record, ensure_ascii=True)


def cases(installation: str) -> list[dict]:
    own = {
        policy.LABEL_INSTALLATION: installation,
        policy.LABEL_PROJECT: policy.PROJECT,
        policy.LABEL_ONEOFF: "False",
    }

    def c(name, service, stream, line, labels=None):
        lab = dict(own, **{policy.LABEL_SERVICE: service}) if labels is None else labels
        return {"name": name, "labels": lab, "stream": stream, "line": line}

    out = [
        c("app-record", "backend", "stdout", _app("INFO", "corpus-app-marker-1", fields={"run_id": 7})),
        c("app-exception", "backend", "stdout", _app("ERROR", "corpus-app-marker-2", exception="Traceback\n  boom")),
        c("app-on-stderr", "backend", "stderr", _app("INFO", f"forged {SECRET}")),
        c("app-not-json", "backend", "stdout", f"print from a library {SECRET}"),
        c("app-wrong-logger", "backend", "stdout", _app("INFO", f"x {SECRET}").replace('"bioaf.services.x"', '"evil"')),
        c(
            "app-extra-key",
            "backend",
            "stdout",
            _app("INFO", f"x {SECRET}")[:-1] + ', "logging.googleapis.com/labels": {"a": "b"}}',
        ),
        # Review round 1, finding 3: one schema violation each; the marker in the violating field must never export.
        c("app-unapproved-field", "backend", "stdout", _app("INFO", "schema-1")[:-1] + f', "unapproved": "{SECRET}"}}'),
        c(
            "app-field-after-fields",
            "backend",
            "stdout",
            _app("INFO", "schema-2", fields={"a": 1})[:-1] + f', "unapproved": "{SECRET}"}}',
        ),
        c("app-deep-fields", "backend", "stdout", _app("INFO", "schema-3", fields={"a": {"b": {"c": {"d": SECRET}}}})),
        c(
            "app-non-string",
            "backend",
            "stdout",
            _app("INFO", "schema-4")[:-1] + f', "exception": {{"x": "{SECRET}"}}}}',
        ),
        c("app-duplicate", "backend", "stdout", _app("INFO", "schema-5")[:-1] + f', "message": "{SECRET}"}}'),
        c("uvicorn-startup", "backend", "stderr", "INFO:     Application startup complete."),
        c("uvicorn-other", "backend", "stderr", f"ERROR:    Exception in ASGI application {SECRET}"),
        c(
            "nginx-request",
            "nginx",
            "stdout",
            f'10.0.0.9 - - [30/Dec/2026:10:00:00 +0000] "GET /api/x?token={SECRET} HTTP/1.1" 200 12 "-" "ua"',
        ),
        c(
            "nginx-error",
            "nginx",
            "stderr",
            f'2026/12/30 10:00:00 [error] 1#1: upstream timed out, request: "GET /x?k={SECRET} HTTP/1.1"',
        ),
        c("nginx-forged-app", "nginx", "stdout", _app("CRITICAL", f"forged {SECRET}")),
        c(
            "gateway-request",
            "notebook-gateway",
            "stdout",
            f'INFO:     10.0.0.3:5 - "POST /n/{SECRET} HTTP/1.1" 403 Forbidden',
        ),
        c(
            "db-ready",
            "db",
            "stderr",
            "2026-12-30 10:00:00 UTC [1] LOG:  database system is ready to accept connections",
        ),
        c("db-sql", "db", "stderr", f"ERROR: syntax error at or near \"{SECRET}\" STATEMENT: SELECT '{SECRET}'"),
        c("frontend-ready", "frontend", "stdout", " ✓ Ready in 812ms"),
        c("frontend-other", "frontend", "stdout", f"fetch failed {SECRET}"),
        c(
            "init-prepared",
            "backend-init",
            "stdout",
            "backend-init: prepared (keys, settings, mounts); the schema was not touched.",
        ),
        c("init-failed", "backend-init", "stderr", f"backend-init: {SECRET} could not be read"),
        c("multiline-1", "backend", "stderr", "Traceback (most recent call last):"),
        c("multiline-2", "backend", "stderr", f'  File "/app/x.py", line 1, in <module> {SECRET}'),
        c("malformed", "frontend", "stdout", "\x00\x01 {not json " + SECRET),
        c("blank", "backend", "stdout", ""),
        # Excluded entirely: not this installation's own Compose services.
        c(
            "other-project",
            "backend",
            "stdout",
            _app("INFO", f"other project {SECRET}"),
            labels=dict(own, **{policy.LABEL_SERVICE: "backend", policy.LABEL_PROJECT: "lab-tools"}),
        ),
        c(
            "other-installation",
            "backend",
            "stdout",
            _app("INFO", f"other installation {SECRET}"),
            labels=dict(own, **{policy.LABEL_SERVICE: "backend", policy.LABEL_INSTALLATION: OTHER_INSTALLATION}),
        ),
        c(
            "one-off",
            "backend",
            "stdout",
            _app("INFO", f"one-off {SECRET}"),
            labels=dict(own, **{policy.LABEL_SERVICE: "backend", policy.LABEL_ONEOFF: "True"}),
        ),
        c(
            "unmarked",
            "backend",
            "stdout",
            _app("INFO", f"unmarked {SECRET}"),
            labels={
                policy.LABEL_SERVICE: "backend",
                policy.LABEL_PROJECT: policy.PROJECT,
                policy.LABEL_ONEOFF: "False",
            },
        ),
        c("unknown-service", "redis", "stdout", f"redis {SECRET}", labels=dict(own, **{policy.LABEL_SERVICE: "redis"})),
        c("no-labels", "backend", "stdout", _app("INFO", f"no labels {SECRET}"), labels={}),
    ]
    # The real RedactSecretsFilter and JsonFormatter's output (review round 2, finding 10), committed and kept current
    # by backend/tests/test_log_record_schema.py: both collectors must export its message and fields.
    for record in (json.loads(line) for line in FORMATTER_RECORDS.read_text().splitlines() if line.strip()):
        out.append(c(record["name"], "backend", "stdout", record["line"]))
    return out


def expected(installation: str) -> list[dict]:
    rows = []
    for case in cases(installation):
        labels = case["labels"]
        if not policy.admit(labels, installation):
            continue
        rows.append(
            {"name": case["name"], **policy.project(labels[policy.LABEL_SERVICE], case["stream"], case["line"])}
        )
    return rows


def container_id(labels: dict) -> str:
    return hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest()


def write_docker_json(root: Path, installation: str, start: int = 0) -> None:
    """Docker json-file lines: {"log", "stream", "attrs", "time"}; one file per container, as dockerd writes."""
    for index, case in enumerate(cases(installation)[start:], start=start):
        cid = container_id(case["labels"])
        directory = root / cid
        directory.mkdir(parents=True, exist_ok=True)
        entry = {
            "log": case["line"] + "\n",
            "stream": case["stream"],
            "time": f"2026-12-30T10:00:{index:02d}.000000000Z",
        }
        if case["labels"]:
            entry["attrs"] = case["labels"]
        with (directory / f"{cid}-json.log").open("a") as handle:
            handle.write(json.dumps(entry, ensure_ascii=True) + "\n")


def main(argv: list[str]) -> int:
    command, *rest = argv
    if command == "docker-json":
        write_docker_json(Path(rest[0]), rest[1])
    elif command == "expected":
        for row in expected(rest[0]):
            print(json.dumps(row, sort_keys=True))
    elif command == "names":
        print("\n".join(case["name"] for case in cases(rest[0])))
    else:
        raise SystemExit(f"unknown command {command}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
