"""The backend's stdout format and the shipped host log policy agree (a fast model, not the agents).

Records are written by the real ``JsonFormatter`` and run through ``installer/host_log_policy`` (the one
definition both managed collectors are rendered from). This proves the formatter's output is what the policy
calls an application record, that the exported fields and time format match, and that nothing else from the
backend's stdout is exported. The real Ops Agent and AWS for Fluent Bit run the same corpus in
``tests/integration/host_logging``; neither run proves delivery to a cloud.

Owner-approved change (plan step 12): non-JSON container output no longer passes through as the Docker envelope.
Only this installation's services are admitted, and an unrecognized body is withheld.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from app.logging_config import JsonFormatter

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    """The host log policy is a host-side script outside the backend package: loaded by path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


policy = _load("host_log_policy", REPO / "installer" / "host_log_policy.py")

CONFIG = REPO / "docker" / "ops-agent-config.yaml"


def _formatted(record: logging.LogRecord) -> str:
    return JsonFormatter().format(record)


@pytest.fixture(scope="module")
def pipeline():
    config = yaml.safe_load(CONFIG.read_text())["logging"]
    return config["processors"], config["service"]["pipelines"]["docker"]["processors"]


def test_the_backend_line_is_an_application_record_with_its_fields():
    record = logging.LogRecord(
        "bioaf.services.work_dir_reaper", logging.WARNING, __file__, 1, "reap %s", ("x\ny",), None
    )
    record.json_fields = {"run_id": 7}
    line = _formatted(record)
    assert policy.is_application_record(line)
    out = policy.project("backend", "stdout", line + "\n")
    assert out["severity"] == "WARNING"
    assert out["logger"] == "bioaf.services.work_dir_reaper"
    assert out["message"] == "reap x\ny"
    assert out["fields"] == {"run_id": 7}
    assert "log" not in out and "time" not in out


def test_an_exception_stays_one_record_with_its_traceback():
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord("bioaf.x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    out = policy.project("backend", "stdout", _formatted(record))
    assert out["severity"] == "ERROR"
    assert "ValueError: boom" in out["exception"]


def test_non_ascii_and_mapping_messages_are_application_records():
    record = logging.LogRecord("bioaf.x", logging.INFO, __file__, 1, {"k": "é "}, None, None)
    assert policy.is_application_record(_formatted(record))
    record = logging.LogRecord("bioaf.x", logging.INFO, __file__, 1, "ünïcode  ", None, None)
    assert policy.project("backend", "stdout", _formatted(record))["message"] == "ünïcode  "


@pytest.mark.parametrize("text", ["INFO:     Uvicorn running on http://0.0.0.0:8000", "[1] plain text", "{not json"])
def test_other_backend_stdout_is_withheld(text):
    assert policy.project("backend", "stdout", text + "\n") == {"service": "backend", "stream": "stdout"}


def test_the_time_format_matches_the_formatter(pipeline):
    processors, _ = pipeline
    line = _formatted(logging.LogRecord("bioaf.x", logging.INFO, __file__, 1, "m", None, None))
    fluent = processors["bioaf_application"]["time_format"]
    datetime.strptime(json.loads(line)["time"], fluent.replace("%L", "%f"))


def test_admission_comes_first_and_names_every_trusted_label(pipeline):
    processors, names = pipeline
    assert names[:2] == ["parse_docker_json", "bioaf_admit"]
    [admit] = processors["bioaf_admit"]["match_any"]
    for label in policy.LOG_LABELS:
        assert f'jsonPayload.attrs."{label}"' in admit


def test_every_formatter_severity_is_a_cloud_logging_severity():
    cloud = {"DEFAULT", "DEBUG", "INFO", "NOTICE", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY"}
    for level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL):
        record = logging.LogRecord("bioaf.x", level, __file__, 1, "m", None, None)
        severity = json.loads(_formatted(record))["severity"]
        assert severity in cloud and severity in policy.SEVERITIES
