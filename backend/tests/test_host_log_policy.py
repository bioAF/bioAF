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


def test_one_collector_image_pin_for_the_host_its_fixtures_and_eks():
    """Owner-approved change (review round 3, finding 7): the digest is defined once, in backend/app/log_collector.json;
    no tracked file states it again (./bioaf, the fixtures and the EKS manifests read that definition)."""
    digest = json.loads((REPO / "backend/app/log_collector.json").read_text())["image"].split("@")[1]
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "grep", "-l", digest], capture_output=True, text=True
    ).stdout.split()
    assert tracked == ["backend/app/log_collector.json"], tracked
    assert policy.COLLECTOR_IMAGE.endswith(digest)


# --- review round 1, finding 3: exactly JsonFormatter's schema, stated independently of project() ---------------

_BASE = '{"time": "2026-12-30T10:00:00.000001Z", "severity": "INFO", "logger": "bioaf.x", "message": "m"'


@pytest.mark.parametrize(
    "line",
    [
        _BASE + ', "unapproved": "synthetic-marker"}',
        _BASE + ', "fields": {"a": 1}, "unapproved": "synthetic-marker"}',
        _BASE + ', "fields": {"a": 1}, "extra": {"b": 2}}',
        _BASE + ', "exception": 7}',
        _BASE + ', "fields": "not an object"}',
        _BASE + ', "fields": [1, 2]}',
        _BASE + ', "fields": {"a": {"b": {"c": {"d": 1}}}}}',
        _BASE + ', "message": "again"}',
        '{"severity": "INFO", "time": "2026-12-30T10:00:00.000001Z", "logger": "bioaf.x", "message": "m"}',
        '{"time": "2026-12-30T10:00:00.000001Z", "severity": "INFO", "logger": "bioaf.x"}',
        _BASE + ', "stack": "s", "exception": "e"}',
    ],
)
def test_anything_but_the_formatters_schema_is_withheld(line):
    assert policy.project("backend", "stdout", line) == {"service": "backend", "stream": "stdout"}


def test_the_formatters_full_schema_is_exported():
    line = _BASE + ', "exception": "e", "stack": "s", "fields": {"a": {"b": [1, null, "x"]}}}'
    out = policy.project("backend", "stdout", line)
    assert out["fields"] == {"a": {"b": [1, None, "x"]}} and out["exception"] == "e" and out["stack"] == "s"


def test_the_schema_is_rendered_into_both_collectors():
    ops = (REPO / "docker/ops-agent-config.yaml").read_text()
    lua = (REPO / "docker/fluent-bit-host.lua").read_text()
    assert f"local FIELDS_DEPTH = {policy.FIELDS_DEPTH}" in lua
    assert 'local ORDER = {"time", "severity", "logger", "message", "exception", "stack", "fields"}' in lua
    assert tuple(policy.APP_KEYS) == ("time", "severity", "logger", "message", "exception", "stack", "fields")
    processors = yaml.safe_load(ops)["logging"]["processors"]
    shape = processors["bioaf_application_shape"]["fields"]["jsonPayload.bioaf_app"]["omit_if"]
    assert shape == "NOT jsonPayload.bioaf_app =~ " + policy._qre(policy.app_record_regex(posix=True))


def test_the_regression_cases_fail_on_the_previous_policy():
    """The cases above are not tautologies: the round-0 policy exported the unapproved field."""
    import subprocess

    old = subprocess.run(
        ["git", "-C", str(REPO), "show", "78106d59:installer/host_log_policy.py"], capture_output=True, text=True
    ).stdout
    if not old:
        pytest.skip("history not available")
    namespace: dict = {"__name__": "old_policy"}
    exec(compile(old, "old_policy", "exec"), namespace)
    leaked = namespace["project"]("backend", "stdout", _BASE + ', "unapproved": "synthetic-marker"}')
    assert leaked.get("unapproved") == "synthetic-marker"


def test_both_docker_buffers_fit_the_host_budget_together():
    """Review round 1, finding 12: the 4 MB ring buffer is separate from the fluentd driver's event buffer, which
    counts events (Docker's default 1,048,576, unbounded in bytes in practice). Both are per container."""
    rendered = policy.render_compose(policy.DRIVERS["ec2"])
    assert f'fluentd-buffer-limit: "{policy.FLUENTD_BUFFER_EVENTS}"' in rendered
    assert f'max-buffer-size: "{policy.RING_BUFFER}"' in rendered
    per_container = policy.RING_BUFFER_BYTES + policy.FLUENTD_BUFFER_EVENTS * policy.DOCKER_LINE_BYTES
    assert len(policy.SERVICES) * per_container <= policy.HOST_LOG_MEMORY_BUDGET
    assert policy.FLUENTD_BUFFER_EVENTS < 1_048_576


# Review round 3, finding 6 (the reviewer's probe): the running-container check reuses the admission decision.
@pytest.mark.parametrize("cloud", ["ec2", "gce"])
@pytest.mark.parametrize(
    "service,one_off", [("backend", "False"), ("backend", "True"), ("other", "False"), (None, None)]
)
def test_driver_verification_agrees_with_admission(cloud, service, one_off):
    installation = "aws-123456789012-us-west-1" if cloud == "ec2" else "gcp-fixture"
    labels = {policy.LABEL_INSTALLATION: installation, policy.LABEL_PROJECT: policy.PROJECT}
    if service:
        labels.update({policy.LABEL_SERVICE: service, policy.LABEL_ONEOFF: one_off})
    driver = policy.DRIVERS[cloud]
    inspected = [
        {
            "Id": "abc",
            "Name": "/backend",
            "Config": {"Labels": labels},
            "HostConfig": {"LogConfig": {"Type": driver, "Config": policy.log_options(driver)}},
        }
    ]
    problems = policy.check_containers(cloud, installation, ["abc"], json.dumps(inspected))
    assert (not problems) == policy.admit(labels, installation)
