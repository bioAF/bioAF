"""The DHI base copy (scripts/base_images.py, .github/workflows/base-images.yml) and its isolation.

bioAF builds on Docker Hardened Images Community bases, which need a Docker account to pull. Only one trusted job
holds that account: it copies reviewed digests to public bioAF GHCR repositories, and every application build pulls
those copies anonymously. These tests prove the copy refuses anything not reviewed, keeps upstream signatures and
attestations, proves the copy is anonymously pullable, and that no application workflow can reach the account.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "base_images.py"
WORKFLOWS = REPO / ".github" / "workflows"
COPY_WORKFLOW = WORKFLOWS / "base-images.yml"
UP = "sha256:" + "1" * 64
OTHER = "sha256:" + "2" * 64


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("base_images", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _entry(**overrides):
    entry = {
        "name": "python-3.12-dev",
        "upstream": "dhi.io/python:3.12-debian13-dev",
        "target": "ghcr.io/bioaf/base-python:3.12-debian13-dev",
        "reviewed_digest": UP,
        "role": "backend builder and maintenance target",
    }
    entry.update(overrides)
    return entry


def _registry(ref: str) -> str:
    """The registry host of an image reference (its first path segment), compared exactly."""
    return ref.split("/", 1)[0]


class FakeRegistry:
    """Records what the copy did; answers digests like crane would."""

    def __init__(self, upstream=UP, copied=UP, anonymous=UP, verified=True):
        self.calls: list[tuple] = []
        self.upstream, self.copied, self.anonymous, self.verified = upstream, copied, anonymous, verified

    def digest(self, ref, *, anonymous=False):
        self.calls.append(("digest", ref, anonymous))
        if anonymous:
            return self.anonymous
        return self.upstream if _registry(ref) == "dhi.io" else self.copied

    def verify(self, ref):
        self.calls.append(("verify", ref))
        if not self.verified:
            raise RuntimeError("no valid signature")

    def copy(self, src, dst):
        self.calls.append(("copy", src, dst))


def test_the_manifest_names_every_selected_base_and_only_bioaf_targets(tool):
    entries = tool.load(REPO)
    names = {e["name"] for e in entries}
    assert {"python-3.12-dev", "python-3.12", "node-24-dev", "node-24", "python-3.11-dev", "python-3.11"} <= names
    for e in entries:
        assert _registry(e["upstream"]) == "dhi.io", e
        assert re.fullmatch(r"ghcr\.io/bioaf/base-[a-z0-9-]+:[\w.-]+", e["target"]), e
        assert e["reviewed_digest"] is None or re.fullmatch(r"sha256:[0-9a-f]{64}", e["reviewed_digest"])


def test_a_reviewed_base_is_verified_copied_and_proven_anonymous(tool):
    registry = FakeRegistry()
    result = tool.copy_one(_entry(), registry)
    assert result == {"name": "python-3.12-dev", "upstream_digest": UP, "copied_digest": UP, "anonymous": True}
    kinds = [c[0] for c in registry.calls]
    assert kinds.index("verify") < kinds.index("copy")
    # The reviewed digest is what is verified and copied, never whatever the tag points at by then.
    assert ("verify", f"dhi.io/python@{UP}") in registry.calls
    assert ("copy", f"dhi.io/python@{UP}", "ghcr.io/bioaf/base-python:3.12-debian13-dev") in registry.calls
    assert ("digest", "ghcr.io/bioaf/base-python:3.12-debian13-dev", True) in registry.calls


def test_an_unreviewed_base_is_never_copied(tool):
    registry = FakeRegistry()
    with pytest.raises(tool.CopyRefused, match="not reviewed"):
        tool.copy_one(_entry(reviewed_digest=None), registry)
    assert not [c for c in registry.calls if c[0] == "copy"]


def test_an_upstream_that_moved_since_review_is_not_copied(tool):
    registry = FakeRegistry(upstream=OTHER)
    with pytest.raises(tool.CopyRefused, match="moved"):
        tool.copy_one(_entry(), registry)
    assert not [c for c in registry.calls if c[0] == "copy"]


def test_an_unverified_signature_stops_before_the_copy(tool):
    registry = FakeRegistry(verified=False)
    with pytest.raises(RuntimeError):
        tool.copy_one(_entry(), registry)
    assert not [c for c in registry.calls if c[0] == "copy"]


@pytest.mark.parametrize(("copied", "anonymous"), [(OTHER, UP), (UP, OTHER), (UP, None)])
def test_a_copy_that_differs_or_is_not_anonymously_pullable_fails(tool, copied, anonymous):
    registry = FakeRegistry(copied=copied, anonymous=anonymous)
    with pytest.raises(tool.CopyRefused):
        tool.copy_one(_entry(), registry)


def test_a_target_outside_bioaf_ghcr_is_refused(tool):
    with pytest.raises(tool.CopyRefused, match="ghcr.io/bioaf"):
        tool.copy_one(_entry(target="docker.io/someone/python:3.12"), FakeRegistry())


def test_resolve_reports_digests_without_copying(tool):
    registry = FakeRegistry(upstream=OTHER)
    report = tool.resolve([_entry()], registry)
    assert report == [
        {
            "name": "python-3.12-dev",
            "upstream": "dhi.io/python:3.12-debian13-dev",
            "digest": OTHER,
            "reviewed_digest": UP,
        }
    ]
    assert [c[0] for c in registry.calls] == ["digest"]


def test_anonymous_lookups_use_an_empty_docker_configuration(tool, tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["env"] = kwargs["env"]
        seen["argv"] = argv

        class Done:
            stdout = UP + "\n"

        return Done()

    monkeypatch.setattr(tool.subprocess, "run", fake_run)
    assert tool.Crane().digest("ghcr.io/bioaf/base-python:3.12", anonymous=True) == UP
    config = Path(seen["env"]["DOCKER_CONFIG"])
    assert json.loads((config / "config.json").read_text()) == {}
    assert seen["argv"][:2] == ["crane", "digest"]


# --- the workflows ---------------------------------------------------------------------------------------------


def _load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    data["on"] = data.pop(True, data.get("on"))
    return data


def test_the_copy_runs_only_by_dispatch_or_schedule_on_the_default_branch():
    wf = _load(COPY_WORKFLOW)
    assert set(wf["on"]) == {"workflow_dispatch", "schedule"}
    assert wf["permissions"] == {}
    for name, job in wf["jobs"].items():
        assert "refs/heads/main" in job["if"], name
        assert "github.repository == 'bioAF/bioAF'" in job["if"], name


def test_only_the_copy_step_holds_the_dhi_account_and_only_copy_can_publish():
    wf = _load(COPY_WORKFLOW)
    for name, job in wf["jobs"].items():
        steps_with_secret = [s for s in job["steps"] if "DHI_" in json.dumps(s)]
        assert all(s.get("name", "").startswith(("Log in to DHI", "Resolve", "Copy")) for s in steps_with_secret), name
        if name == "copy":
            assert job["permissions"] == {"contents": "read", "packages": "write"}
            assert job["environment"] == "base-image-copy"
        else:
            assert "packages" not in job.get("permissions", {}), name


@pytest.mark.parametrize("path", sorted(p for p in WORKFLOWS.glob("*.yml") if p != COPY_WORKFLOW), ids=lambda p: p.name)
def test_no_application_workflow_touches_dhi_or_its_account(path):
    text = path.read_text()
    assert "dhi.io" not in text
    assert "DHI_" not in text


def test_the_scheduled_copy_resolves_and_never_publishes():
    # A schedule reports upstream digests for review; only a dispatch with mode copy publishes.
    wf = _load(COPY_WORKFLOW)
    copy_if = wf["jobs"]["copy"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in copy_if and "inputs.mode == 'copy'" in copy_if
