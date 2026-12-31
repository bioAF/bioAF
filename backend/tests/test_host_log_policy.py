"""The host log policy is one definition, rendered into each managed collector's configuration.

The committed collector configurations and Compose logging overrides are exactly the renderer's output, and the
reference semantics (``host_log_policy.admit`` and ``project``) give the expected result for the shared corpus
the real collectors run in ``tests/integration/host_logging``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    """The host-side modules are scripts outside the backend package: loaded by path, not installed."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


policy = _load("host_log_policy", REPO / "installer" / "host_log_policy.py")
corpus = _load("corpus", REPO / "tests" / "integration" / "host_logging" / "corpus.py")

INSTALLATION = "aws-123456789012-us-west-1"


def test_the_committed_configurations_are_the_rendered_policy():
    result = subprocess.run(
        [sys.executable, str(REPO / "installer" / "host_log_policy.py"), "write", "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("driver", ["gce", "ec2"])
def test_every_production_service_gets_the_shared_logging_and_the_installation_marker(driver):
    compose = yaml.safe_load((REPO / f"docker/docker-compose.logging-{driver}.yml").read_text())
    base = yaml.safe_load((REPO / "docker/docker-compose.yml").read_text())
    assert set(compose["services"]) == set(base["services"]) == set(policy.SERVICES)
    for spec in compose["services"].values():
        assert spec["logging"] == compose["x-bioaf-logging"]
        assert spec["labels"][policy.LABEL_INSTALLATION].startswith("${BIOAF_LOG_INSTALLATION:?")
    options = compose["x-bioaf-logging"]["options"]
    assert options["labels"].split(",") == list(policy.LOG_LABELS)
    assert "env" not in options and "env-regex" not in options


def test_the_ec2_driver_never_blocks_a_service():
    options = yaml.safe_load((REPO / "docker/docker-compose.logging-ec2.yml").read_text())["x-bioaf-logging"]["options"]
    assert options["mode"] == "non-blocking" and options["fluentd-async"] == "true"
    assert options["fluentd-address"].startswith("unix:///")


def test_the_collector_filters_use_no_backslash_escapes():
    """The Ops Agent's filter language keeps escapes other than \\" literally (found by the fixture)."""
    processors = yaml.safe_load((REPO / "docker/ops-agent-config.yaml").read_text())["logging"]["processors"]
    filters = [f for spec in processors.values() for f in spec.get("match_any", [])]
    filters += [
        field["omit_if"]
        for spec in processors.values()
        for field in (spec.get("fields") or {}).values()
        if "omit_if" in field
    ]
    assert filters
    for text in filters:
        assert "\\" not in text.replace('\\"', ""), text


@pytest.mark.parametrize("case", corpus.cases(INSTALLATION), ids=lambda c: c["name"])
def test_nothing_withheld_reaches_an_export(case):
    labels = case["labels"]
    if not policy.admit(labels, INSTALLATION):
        return
    out = policy.project(labels[policy.LABEL_SERVICE], case["stream"], case["line"])
    assert corpus.SECRET not in json.dumps(out)


def test_only_this_installations_own_services_are_admitted():
    admitted = {c["name"] for c in corpus.cases(INSTALLATION) if policy.admit(c["labels"], INSTALLATION)}
    for excluded in ("other-project", "other-installation", "one-off", "unmarked", "unknown-service", "no-labels"):
        assert excluded not in admitted


@pytest.mark.parametrize(
    "line",
    [
        '{"time": "2026-12-30T10:00:00.1Z", "severity": "INFO", "logger": "bioaf.x", "message": "m", "service": "x"}',
        '{"time": "2026-12-30T10:00:00.1Z", "severity": "INFO", "logger": "bioaf.x", "message": "m", '
        '"logging.googleapis.com/labels": {"a": "b"}}',
        '{"time": "2026-12-30T10:00:00.1Z", "severity": "LOUD", "logger": "bioaf.x", "message": "m"}',
        '{"time": "2026-12-30T10:00:00.1Z", "severity": "INFO", "logger": "evil", "message": "m"}',
    ],
)
def test_a_lookalike_application_record_is_withheld(line):
    assert policy.project("backend", "stdout", line) == {"service": "backend", "stream": "stdout"}


def test_a_reserved_name_inside_the_message_is_still_an_application_record():
    line = json.dumps(
        {"time": "2026-12-30T10:00:00.1Z", "severity": "INFO", "logger": "bioaf.x", "message": ', "service": "x"'}
    )
    assert policy.project("backend", "stdout", line)["message"] == ', "service": "x"'


def test_a_request_exports_its_method_and_status_never_its_target():
    out = policy.project("nginx", "stdout", '1.2.3.4 - - [x] "GET /a?token=s3cr3t HTTP/1.1" 404 1 "-" "-"')
    assert out == {"service": "nginx", "stream": "stdout", "event": "request", "method": "GET", "status": 404}


def _pins(path: Path) -> set[str]:
    import re

    return set(re.findall(r"aws-for-fluent-bit@sha256:[0-9a-f]{64}", path.read_text()))


def test_one_collector_image_pin_for_the_host_and_its_fixture():
    host = _pins(REPO / "bioaf")
    assert len(host) == 1
    assert _pins(REPO / "tests/integration/host_logging/fluent_bit_fixture.sh") == host
