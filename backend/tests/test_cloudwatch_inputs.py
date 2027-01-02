"""The CloudWatch agent's effective inputs decide EC2 overlap (review round 9, finding 2).

``installer/cloudwatch_inputs.py`` is the host-side decoder ``bioaf cloudwatch_agent_container_collection`` runs over
private copies of the agent's configuration files. It is a script outside the backend package, loaded by path.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "installer" / "cloudwatch_inputs.py"
_spec = importlib.util.spec_from_file_location("cloudwatch_inputs", SCRIPT)
assert _spec is not None and _spec.loader is not None
inputs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inputs)


def _collect(path: str) -> str:
    return json.dumps({"logs": {"logs_collected": {"files": {"collect_list": [{"file_path": path}]}}}})


@pytest.mark.parametrize(
    ("path", "overlap"),
    [
        ("/var/lib/docker/containers/*/*.log", True),
        ("/var/lib/docker/*/*/*.log", True),
        ("/var/lib/*/containers/*/*-json.log", True),
        ("/var/**", True),
        ("/*.log", True),
        ("/var/lib/docker/containers/abc/abc-json.log", True),
        # Review round 10, finding 2: normalized before the decision.
        ("/var/lib/docker/./containers/*/*.log", True),
        ("/var/lib/docker//containers/*/*.log", True),
        ("/var/log/../lib/docker/containers/*/*.log", True),
        ("/var/log/mail/*.log", False),
        ("/opt/aws/amazon-cloudwatch-agent/logs/*.log", False),
        ("/var/lib/dockerd/*.log", False),
    ],
)
def test_a_path_overlaps_when_it_can_reach_the_container_log_directory(path, overlap):
    assert inputs.overlaps(path) is overlap


def _write(directory: Path, relative: str, text: str) -> None:
    """A private copy as bioaf names it: an index, then the path relative to the agent's directory (/ as __)."""
    index = len(list(directory.iterdir()))
    (directory / f"{index}__{relative.replace('/', '__')}").write_text(text)


def _run(directory: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True)


def test_escaped_slashes_in_a_fragment_are_decoded_before_the_decision(tmp_path):
    _write(tmp_path, "amazon-cloudwatch-agent.json", '{"logs": {}}\n')
    _write(
        tmp_path,
        "amazon-cloudwatch-agent.d/file_extra.json",
        _collect("/var/lib/docker/containers/*/*.log").replace("/", r"\/"),
    )
    assert inputs.main(str(tmp_path)) == "overlap"


def test_only_file_path_decides_so_a_log_group_named_docker_is_unrelated(tmp_path):
    entry = {"file_path": "/var/log/mail/*.log", "log_group_name": "docker", "log_stream_name": "/var/lib/docker"}
    _write(
        tmp_path,
        "amazon-cloudwatch-agent.json",
        json.dumps({"logs": {"logs_collected": {"files": {"collect_list": [entry]}}}}),
    )
    assert inputs.main(str(tmp_path)) == "none"


def test_toml_entries_are_decoded_and_other_files_without_inputs_are_ignored(tmp_path):
    _write(tmp_path, "amazon-cloudwatch-agent.json", _collect("/var/log/mail/*.log"))
    _write(tmp_path, "common-config.toml", '[credentials]\n  shared_credential_profile = "default"\n')
    _write(tmp_path, "env-config.yaml", "region: us-west-1\n")
    assert inputs.main(str(tmp_path)) == "none"
    _write(tmp_path, "amazon-cloudwatch-agent.toml", 'file_path = "/var/lib/docker/*/*/*.log"\n')
    assert inputs.main(str(tmp_path)) == "overlap"


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        ("amazon-cloudwatch-agent.d/file_extra.json", '{"logs":{"logs_collected":'),  # truncated JSON
        ("amazon-cloudwatch-agent.d/extra", "not json"),  # a fragment is always JSON
        ("amazon-cloudwatch-agent.toml", "file_path = /var/lib/docker/containers/*.log\n"),  # undecodable entry
        ("other.yaml", "file_path: /var/lib/docker/containers/*.log\n"),  # an input in a format not decoded
        ("amazon-cloudwatch-agent.json", _collect("relative/*.log")),  # not an absolute path
    ],
)
def test_an_input_that_cannot_be_decoded_is_uncertain_never_none(tmp_path, relative, text):
    _write(tmp_path, relative, text)
    result = _run(tmp_path)
    assert result.returncode != 0 and result.stdout.strip() not in {"none", "overlap"}, result


def test_a_file_that_is_not_text_is_uncertain(tmp_path):
    (tmp_path / "0__amazon-cloudwatch-agent.json").write_bytes(b"\xff\xfe not text")
    result = _run(tmp_path)
    assert result.returncode != 0 and result.stdout.strip() not in {"none", "overlap"}
