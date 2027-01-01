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
        ("/var/log/mail/*.log", False),
        ("/opt/aws/amazon-cloudwatch-agent/logs/*.log", False),
        ("/var/lib/dockerd/*.log", False),
    ],
)
def test_a_path_overlaps_when_it_can_reach_the_container_log_directory(path, overlap):
    assert inputs.overlaps(path) is overlap


def test_escaped_slashes_are_decoded_before_the_decision(tmp_path):
    (tmp_path / "0").write_text('{"logs": {}}\n')
    (tmp_path / "1").write_text(_collect("/var/lib/docker/containers/*/*.log").replace("/", r"\/"))
    assert inputs.main(str(tmp_path)) == "overlap"


def test_every_fragment_is_read_and_unrelated_inputs_are_none(tmp_path):
    (tmp_path / "0").write_text(_collect("/var/log/mail/*.log"))
    (tmp_path / "1").write_text('[agent]\n  region = "us-west-1"\n')
    assert inputs.main(str(tmp_path)) == "none"
    (tmp_path / "2").write_text('file_path = "/var/lib/docker/*/*/*.log"\n')
    assert inputs.main(str(tmp_path)) == "overlap"


def test_a_file_that_cannot_be_decoded_is_a_failure_not_none(tmp_path):
    (tmp_path / "0").write_bytes(b"\xff\xfe not text")
    result = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)], capture_output=True, text=True)
    assert result.returncode != 0 and result.stdout.strip() not in {"none", "overlap"}
