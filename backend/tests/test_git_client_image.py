"""Git over SSH from notebook sidecars and custom-pipeline clones runs one recorded, digest-pinned client.

The ``alpine/git`` client was pulled by moving tag (``:latest`` / untagged), so the SSH client that negotiated with
the Git server, and what it could negotiate, changed without review. It is now one pin in docker/image-inputs.json,
owned by the Git trust module (dec-sec step 03). At this pin OpenSSH 10.6p2 prefers ``mlkem768x25519-sha256``
(measured in tests/shell/test_git_ssh_clients.bats).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.platform import git_trust
from app.settings_contract import ComputeMode

REPO = Path(__file__).resolve().parents[2]
RECORDED = {e["name"]: e for e in json.loads((REPO / "docker" / "image-inputs.json").read_text())["images"]}


def test_the_git_client_is_the_recorded_pin():
    entry = RECORDED["alpine-git"]
    assert git_trust.GIT_CLIENT_IMAGE == entry["reference"]
    assert "@sha256:" in git_trust.GIT_CLIENT_IMAGE
    assert ":latest" not in git_trust.GIT_CLIENT_IMAGE
    assert "backend/app/platform/git_trust.py" in entry["consumers"]


def test_custom_pipeline_clone_runs_the_pinned_client():
    from app.services.custom_pipeline_service import CustomPipelineService

    step = CustomPipelineService._build_git_clone_init(
        SimpleNamespace(git_ssh_url="git@github.com:o/a.git", display_name="a"),
        known_hosts=git_trust.github_known_hosts(),
    )
    assert step.image == git_trust.GIT_CLIENT_IMAGE
    assert "StrictHostKeyChecking=yes" in step.command[-1]


@pytest.fixture
def notebook_adapter(mode_adapter_factory):
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider

    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    return provider


def test_notebook_git_autocommit_sidecar_runs_the_pinned_client(notebook_adapter):
    spec = {
        "session_type": "jupyter",
        "session_id": 42,
        "user_id": 7,
        "resource_profile": "small",
        "cpu_cores": 2,
        "memory_gb": 4,
        "experiment_id": None,
        "git_config": {"repo_url": "git@github.com:o/n.git", "branch": "session/42"},
    }
    storage = MagicMock()
    storage.build_uri.side_effect = lambda b, k: f"gs://{b}/{k}"
    storage.staging_image.return_value = "staging"
    storage.sync_in_command.side_effect = lambda prefix, d: ["/bin/sh", "-c", "true"]
    with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
        manifest = notebook_adapter._build_pod_manifest(spec, has_gcs_secret=False)
    sidecars = [c for c in manifest["spec"]["containers"] if c["name"] == "git-autocommit"]
    assert len(sidecars) == 1
    assert sidecars[0]["image"] == git_trust.GIT_CLIENT_IMAGE
