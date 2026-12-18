"""Every part of a notebook save is checked on its own, and nothing unconfirmed looks saved or empty.

Home, ``/outputs``, script capture and the output listing are separate steps. A failed copy in the
script batch, a missing exit status, a denied listing or a listing that cannot be read keeps the Pod
for a retry (the existing pending-save path), as a failed home or outputs sync already does. An empty
session prefix is a complete, empty listing. GCP keeps its in-Pod ``gsutil ls``; S3 keeps its
adapter listing; both answer through one discovery result.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.notebooks.kubernetes import EXIT_MARKER, KubernetesNotebookProvider
from app.settings_contract import ComputeMode
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service
from tests.test_notebook_terminate_safety import POD, SVC, _storage, _terminate


@pytest.fixture
def adapter(mode_adapter_factory):
    import time

    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    return provider


def _owned():
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    return core


def _is_script_capture(command: str) -> bool:
    return "-maxdepth 3" in command


@pytest.mark.parametrize("mode", ["raises", "exits nonzero"])
@pytest.mark.asyncio
async def test_a_failed_script_capture_keeps_the_pod(adapter, mode):
    core = _owned()
    kwargs = {"failing": _is_script_capture} if mode == "raises" else {"exits_nonzero": _is_script_capture}
    result, execs = await _terminate(adapter, core, **kwargs)
    assert any(_is_script_capture(c) for c in execs)
    assert result["save_failed"] is True
    assert core.deletes() == []
    assert POD in core.pods and SVC in core.services


@pytest.mark.asyncio
async def test_an_unreadable_s3_listing_keeps_the_pod_instead_of_registering_nothing(adapter):
    core = _owned()
    storage = _storage()
    storage.list_objects = AsyncMock(side_effect=PermissionError("AccessDenied"))
    adapter._get_k8s_core_client = lambda: core

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        return f"ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in command else "ok\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/7/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
        )
    assert result["save_failed"] is True
    assert core.deletes() == []


def _gcs_terminate(adapter, core, listing_output: str):
    """Stop session 42 against GCS: every save step exits 0; the in-Pod listing prints ``listing_output``."""
    from app.adapters.storage.gcs import GcsStorageProvider

    adapter._get_k8s_core_client = lambda: core
    gcs = GcsStorageProvider.__new__(GcsStorageProvider)

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        if "gsutil ls" in command:
            return listing_output
        return f"ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in command else "ok\n"

    return gcs, stream


async def _run_gcs(adapter, core, listing_output):
    gcs, stream = _gcs_terminate(adapter, core, listing_output)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=gcs),
        patch.object(type(gcs), "cli_auth_command", lambda self, key: ""),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        return await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="gs://bioaf-working/notebooks/7/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
        )


@pytest.mark.asyncio
async def test_a_denied_gcs_listing_keeps_the_pod(adapter):
    core = _owned()
    denied = "AccessDeniedException: 403 runner does not have storage.objects.list access\n" + f"{EXIT_MARKER}1\n"
    result = await _run_gcs(adapter, core, denied)
    assert result["save_failed"] is True
    assert core.deletes() == []


@pytest.mark.asyncio
async def test_an_empty_gcs_session_prefix_is_a_complete_empty_listing(adapter):
    core = _owned()
    empty = "CommandException: One or more URLs matched no objects.\n" + f"{EXIT_MARKER}1\n"
    result = await _run_gcs(adapter, core, empty)
    assert not result.get("save_failed")
    assert result["output_files"] == []
    assert not core.pods and not core.services


@pytest.mark.asyncio
async def test_a_gcs_listing_is_parsed_when_it_succeeds(adapter):
    core = _owned()
    listing = (
        "      1024  2026-12-17T10:00:00Z  gs://bioaf-working/sessions/42/outputs/plot.png\n"
        "TOTAL: 1 objects, 1024 bytes (1 KiB)\n"
        f"{EXIT_MARKER}0\n"
    )
    result = await _run_gcs(adapter, core, listing)
    assert not result.get("save_failed")
    assert [f["gcs_uri"] for f in result["output_files"]] == ["gs://bioaf-working/sessions/42/outputs/plot.png"]
