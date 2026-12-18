"""Characterization of the two notebook launch routes' image and session-type handling (step 10, 2.1).

Recorded, not changed: the legacy ``POST /api/notebooks/sessions`` passes no image, so the adapter falls
back to the unpinned ``bioaf-scrna:latest``, and it drops ``input_file_ids``; the UI uses the v1 route.
The v1 route accepts any ``session_type`` string, but only Jupyter and RStudio can produce a Pod from
a browser request: the other types need inputs the browser path never supplies, so the manifest
builder refuses them before anything is created.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.exceptions import ValidationError
from app.settings_contract import ComputeMode


def _manifest(mode_adapter_factory, spec):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    storage = S3StorageProvider.__new__(S3StorageProvider)
    with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
        return provider._build_pod_manifest(spec)


def test_a_launch_without_an_image_uses_the_documented_fallback(mode_adapter_factory):
    manifest = _manifest(mode_adapter_factory, {"session_type": "jupyter", "session_id": 1, "user_id": 2})
    [notebook] = [c for c in manifest["spec"]["containers"] if c["name"] == "notebook"]
    assert notebook["image"] == "bioaf-scrna:latest"


def test_a_launch_with_an_image_uses_it(mode_adapter_factory):
    image = "registry.example/bioaf-env@sha256:" + "b" * 64
    manifest = _manifest(
        mode_adapter_factory, {"session_type": "jupyter", "session_id": 1, "user_id": 2, "image": image}
    )
    [notebook] = [c for c in manifest["spec"]["containers"] if c["name"] == "notebook"]
    assert notebook["image"] == image


@pytest.mark.parametrize("session_type", ["headless", "ssh", "anything-else"])
def test_a_browser_request_for_another_session_type_builds_no_pod(mode_adapter_factory, session_type):
    """The browser path supplies neither a notebook document nor Work Node credentials."""
    with pytest.raises(ValidationError):
        _manifest(mode_adapter_factory, {"session_type": session_type, "session_id": 1, "user_id": 2})


@pytest.mark.asyncio
async def test_the_legacy_route_passes_no_image_and_no_inputs(client, session, comp_bio_token, monkeypatch):
    from app.services import notebook_service

    seen = {}

    async def launch(session_, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(notebook_service.NotebookService, "launch_session", staticmethod(launch))
    with pytest.raises(RuntimeError):
        await client.post(
            "/api/notebooks/sessions",
            json={"session_type": "jupyter", "resource_profile": "small", "input_file_ids": [5]},
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert "image" not in seen and "input_file_ids" not in seen
