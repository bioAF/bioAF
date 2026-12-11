"""Bounded prefetch of the transport fixtures' pinned images (scripts/ci/prefetch_images.py; dec-sec step 05).

Before a crypto-fixtures shard runs, every image it needs is pulled once, by digest, inside a ten-minute preparation
deadline. Only a clearly identified registry or download transport failure is retried, at most once. A tag-only
reference is refused before anything is pulled. Exhausted downloads fail the job as an infrastructure failure, never
a skip, and the result names each image's outcome and time. A fake `docker` stands in for the daemon.

Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "prefetch_images.py"
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys, time
state = os.environ["FAKE_STATE"]
log = os.path.join(state, "log")
with open(log, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
plan = json.load(open(os.path.join(state, "plan.json")))
args = sys.argv[1:]
if args[0] == "pull":
    ref = args[-1]
    key = os.path.join(state, "count-" + ref.replace("/", "_").replace(":", "_").replace("@", "_"))
    n = int(open(key).read()) if os.path.exists(key) else 0
    open(key, "w").write(str(n + 1))
    outcomes = plan.get(ref, ["ok"])
    outcome = outcomes[min(n, len(outcomes) - 1)]
    if outcome == "sleep":
        time.sleep(30)
    if outcome == "ok":
        open(os.path.join(state, "have-" + ref.split("@")[1]), "w").write("")
        sys.exit(0)
    sys.stderr.write(outcome + "\n")
    sys.exit(1)
if args[0] == "image" and args[1] == "inspect":
    ref = args[-1]
    digest = ref.split("@")[1]
    if os.path.exists(os.path.join(state, "have-" + digest)):
        repo = ref.split("@")[0].rsplit(":", 1)[0]
        wrong = plan.get("wrong-digest", [])
        print(json.dumps([repo + "@" + ("sha256:" + "9" * 64 if ref in wrong else digest)]))
        sys.exit(0)
    sys.stderr.write("Error: No such image\n")
    sys.exit(1)
sys.exit(2)
"""


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    return {"PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_STATE": str(state)}, state


def refs_dir(tmp_path: Path, refs: dict[str, str]) -> Path:
    d = tmp_path / "refs"
    d.mkdir()
    for name, ref in refs.items():
        (d / f"{name}.ref").write_text(ref + "\n")
    return d


def run(env_state, args, plan=None, deadline="600"):
    env, state = env_state
    (state / "plan.json").write_text(json.dumps(plan or {}))
    report = state.parent / "report.json"
    done = subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--deadline", deadline, "--report", str(report)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    data = json.loads(report.read_text()) if report.exists() else None
    pulls = (
        [line for line in (state / "log").read_text().splitlines() if line.startswith("pull")]
        if (state / "log").exists()
        else []
    )
    return done, data, pulls


def test_every_pinned_image_is_pulled_once_by_digest_and_verified(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}", "b": f"ubuntu:2@{D2}"})
    done, report, pulls = run(env, ["--ref-dir", str(d)])
    assert done.returncode == 0, done.stdout + done.stderr
    assert report["status"] == "ready"
    assert sorted(i["reference"] for i in report["images"]) == [f"alpine:1@{D1}", f"ubuntu:2@{D2}"]
    assert all(i["outcome"] == "pulled" and i["attempts"] == 1 for i in report["images"])
    assert len(pulls) == 2 and all("--platform linux/amd64" in p for p in pulls)


def test_image_inputs_are_resolved_by_name(tmp_path, env):
    inputs = tmp_path / "image-inputs.json"
    inputs.write_text(json.dumps({"images": [{"name": "aws-cli", "reference": f"amazon/aws-cli:2@{D1}"}]}))
    done, report, _ = run(env, ["--image-inputs", str(inputs), "--image-input", "aws-cli"])
    assert done.returncode == 0, done.stderr
    assert report["images"][0]["reference"] == f"amazon/aws-cli:2@{D1}"


def test_a_missing_image_input_name_is_a_usage_error(tmp_path, env):
    inputs = tmp_path / "image-inputs.json"
    inputs.write_text(json.dumps({"images": []}))
    done, _, pulls = run(env, ["--image-inputs", str(inputs), "--image-input", "nope"])
    assert done.returncode == 2 and not pulls and "nope" in done.stdout + done.stderr


def test_a_tag_only_reference_is_refused_before_any_pull(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}", "b": "ubuntu:latest"})
    done, report, pulls = run(env, ["--ref-dir", str(d)])
    assert done.returncode == 2
    assert pulls == []
    assert "ubuntu:latest" in done.stdout + done.stderr


@pytest.mark.parametrize(
    "transient",
    [
        'Error response from daemon: Get "https://registry-1.docker.io/v2/": net/http: TLS handshake timeout',
        "error pulling image configuration: download failed after attempts=6: dial tcp: i/o timeout",
        "Error response from daemon: received unexpected HTTP status: 503 Service Unavailable",
        "read: connection reset by peer",
    ],
)
def test_a_registry_transport_failure_is_retried_once(tmp_path, env, transient):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}"})
    done, report, pulls = run(env, ["--ref-dir", str(d)], plan={f"alpine:1@{D1}": [transient, "ok"]})
    assert done.returncode == 0, done.stdout + done.stderr
    assert report["images"][0]["attempts"] == 2 and report["images"][0]["outcome"] == "pulled"
    assert len(pulls) == 2


def test_a_second_transport_failure_fails_as_infrastructure(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}"})
    t = "net/http: TLS handshake timeout"
    done, report, pulls = run(env, ["--ref-dir", str(d)], plan={f"alpine:1@{D1}": [t, t, "ok"]})
    assert done.returncode == 3
    assert report["status"] == "infrastructure_failure"
    assert report["images"][0]["outcome"] == "download_failed" and len(pulls) == 2
    assert "infrastructure" in done.stdout


def test_a_non_transport_failure_is_not_retried(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}"})
    done, report, pulls = run(
        env, ["--ref-dir", str(d)], plan={f"alpine:1@{D1}": ["manifest unknown: manifest unknown", "ok"]}
    )
    assert done.returncode == 3 and len(pulls) == 1
    assert report["images"][0]["outcome"] == "download_failed"


def test_a_pulled_image_with_another_digest_fails(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}"})
    done, report, _ = run(env, ["--ref-dir", str(d)], plan={"wrong-digest": [f"alpine:1@{D1}"]})
    assert done.returncode == 3
    assert report["images"][0]["outcome"] == "digest_mismatch"


def test_the_preparation_deadline_bounds_every_pull(tmp_path, env):
    d = refs_dir(tmp_path, {"a": f"alpine:1@{D1}", "b": f"ubuntu:2@{D2}"})
    done, report, pulls = run(env, ["--ref-dir", str(d)], plan={f"alpine:1@{D1}": ["sleep"]}, deadline="2")
    assert done.returncode == 3
    assert report["status"] == "infrastructure_failure"
    outcomes = {i["reference"]: i["outcome"] for i in report["images"]}
    assert outcomes[f"alpine:1@{D1}"] == "deadline_exceeded"
    assert outcomes[f"ubuntu:2@{D2}"] in ("not_attempted", "deadline_exceeded")
