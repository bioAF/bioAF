"""One schema for the backend's application record, shared by the formatter and both host collectors (review
round 2, finding 10).

``app/log_record_schema.json`` is the only definition: ``JsonFormatter`` writes exactly that shape (fields nested
deeper than the limit are kept as a JSON string at the limit, so a sanitized diagnostic is never dropped) and
``installer/host_log_policy.py`` renders its reference check, the Ops Agent regex and the EC2 Lua check from it.
The real filter and formatter's output, committed in ``tests/integration/host_logging/formatter_records.jsonl``,
is fed through both real collectors by the host fixtures; this file keeps that output current.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from app.logging_config import JsonFormatter, RedactSecretsFilter
from tests.test_host_log_policy import policy

REPO = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((REPO / "backend" / "app" / "log_record_schema.json").read_text())
GOLDEN = REPO / "tests" / "integration" / "host_logging" / "formatter_records.jsonl"
SECRET = "formatter-secret-marker-93b1"


def _formatted(message, *, fields=None, exc=False, name="bioaf.services.example") -> str:
    record = logging.LogRecord(name, logging.INFO, __file__, 1, message, None, None)
    record.created = 1798675200.123456
    if fields is not None:
        record.json_fields = fields
    if exc:
        # The formatted traceback text (a real one names this machine's paths; the committed record must not).
        record.exc_text = 'Traceback (most recent call last):\n  File "worker.py", line 3, in run\nRuntimeError: boom'
        record.levelno, record.levelname = logging.ERROR, "ERROR"
    from unittest.mock import patch

    from app.config import settings

    # A live secret the filter knows (the JWT signing key slot), so the committed records show it redacted.
    with patch.object(settings, "jwt_secret_key", SECRET):
        RedactSecretsFilter().filter(record)
    return JsonFormatter().format(record)


def _records() -> list[tuple[str, str]]:
    """(case name, the real formatter's line) for the records the host fixtures replay."""
    return [
        ("formatter-nested", _formatted("nested diagnostic", fields={"nested": {"one": {"two": {"value": 7}}}})),
        ("formatter-shallow", _formatted("shallow diagnostic", fields={"run_id": 12, "ok": True})),
        ("formatter-list", _formatted("list diagnostic", fields={"steps": [{"name": "a"}, {"name": "b", "n": [1]}]})),
        ("formatter-redacted", _formatted(f"token={SECRET} used", fields={"token": SECRET})),
        ("formatter-exception", _formatted("failed diagnostic", exc=True)),
    ]


def test_the_formatter_and_the_host_policy_read_one_schema():
    assert list(policy.APP_KEYS) == SCHEMA["keys"]
    assert len(policy.APP_REQUIRED) == SCHEMA["required"]
    assert policy.FIELDS_DEPTH == SCHEMA["fields_depth"]
    lua = policy.render_fluent_bit_lua()
    assert "@ORDER@" not in lua and "@REQUIRED@" not in lua
    order = "{" + ", ".join(json.dumps(k) for k in SCHEMA["keys"]) + "}"
    assert f"local ORDER = {order}" in lua and f"local REQUIRED = {SCHEMA['required']}" in lua


@pytest.mark.parametrize("name,line", _records(), ids=[n for n, _ in _records()])
def test_the_real_formatters_records_keep_their_message_and_fields_on_the_host(name, line):
    exported = policy.project("backend", "stdout", line)
    record = json.loads(line)
    assert exported.get("message") == record["message"], exported
    if "fields" in record:
        assert exported.get("fields") == record["fields"]
    assert SECRET not in line


def test_a_field_nested_past_the_limit_is_kept_as_text_at_the_limit():
    record = json.loads(_formatted("x", fields={"nested": {"one": {"two": {"value": 7}}}}))
    two = record["fields"]["nested"]["one"]["two"]
    assert isinstance(two, str) and json.loads(two) == {"value": 7}


def test_the_committed_formatter_records_are_the_formatters_current_output():
    lines = [json.dumps({"name": name, "line": line}) for name, line in _records()]
    if os.environ.get("BIOAF_WRITE_FORMATTER_RECORDS") == "1":
        GOLDEN.write_text("\n".join(lines) + "\n")
    committed = GOLDEN.read_text().splitlines() if GOLDEN.exists() else []
    assert committed == lines, "regenerate with BIOAF_WRITE_FORMATTER_RECORDS=1 and review"


def test_the_host_corpus_replays_the_formatter_records():
    from tests.test_host_log_policy import corpus

    names = {case["name"] for case in corpus.cases("aws-123456789012-us-west-1")}
    assert {name for name, _ in _records()} <= names


@pytest.mark.parametrize(
    "fields",
    [
        {"obj": object()},  # not JSON: a type placeholder, never its repr
        {"ratio": float("nan"), "big": float("inf")},  # not finite: text
        {"ctl": "line\x00one\x1b[31m two"},  # control characters, escaped
        {"deep": {"a": {"b": {"c": {"d": {"e": 1}}}}}},  # past the depth limit: text at the limit
    ],
    ids=["object", "non-finite", "control", "deep"],
)
def test_unsafe_unregistered_values_leave_the_producer_in_the_accepted_shape(fields):
    """Review round 2, open item for finding 10: values the secret filter does not know are still written in the
    schema's shape (escaped, typed or as text), so the host never withholds or mangles the record because of them."""
    line = _formatted("unsafe values", fields=fields)
    assert "\x00" not in line and "\x1b" not in line and "object at 0x" not in line
    exported = policy.project("backend", "stdout", line)
    assert exported.get("message") == "unsafe values"
    assert exported.get("fields") == json.loads(line)["fields"]


def test_a_cycle_in_the_fields_is_cut_and_the_record_still_leaves_whole():
    cyclic: dict = {"name": "x"}
    cyclic["self"] = cyclic
    line = _formatted("cyclic", fields={"c": cyclic})
    exported = policy.project("backend", "stdout", line)
    assert exported.get("message") == "cyclic" and "<cycle>" in line
