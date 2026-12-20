"""Tests for the K8s notebook adapter's gsutil-ls parser + pod-exec sync.

BAL rework, Phase 5: the gsutil-ls parser moved out of app.services into the
notebook adapter package (draining the adapter->service inversion), and the
pod-exec home-dir sync became a NotebookProvider method (draining the kubernetes
SDK import from app.services).

Stage 4d.4: the directory-sync command builders that used to live here moved to
the StorageProvider CopyStager seam (``sync_in_command`` / ``sync_out_command``);
those are covered by test_storage_staging_image. The gsutil-ls parser stays here
(the remaining GCS-coupled teardown island).
"""

import pytest
from unittest.mock import MagicMock, patch

from app.settings_contract import ComputeMode
from app.adapters.notebooks.gcs_sync import parse_gsutil_ls_output


def test_parse_gsutil_ls_output():
    raw = (
        "  1234  2026-04-04T12:00:00Z  gs://bucket/out/result.h5ad\n"
        "  10    2026-04-04T12:00:00Z  gs://bucket/out/.bash_history\n"
        "TOTAL: 2 objects, 1244 bytes\n"
    )
    files = parse_gsutil_ls_output(raw)
    assert files == [{"gcs_uri": "gs://bucket/out/result.h5ad", "size_bytes": 1234, "filename": "result.h5ad"}]


@pytest.mark.asyncio
async def test_sync_session_storage_execs_in_pod(mode_adapter_factory):
    """The pod-exec sync runs gsutil rsync inside the named pod via the adapter."""
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider

    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import INSTANCE, on_instance, recorded
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    adapter = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    adapter._api_client = MagicMock()
    adapter._client_created_at = __import__("time").monotonic()
    core = FakeCore(pods=[notebook_pod(42, 7)])
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    # The real client returns captured output only; the save reports its own exit status (step 10).
    from app.adapters.notebooks.kubernetes import EXIT_MARKER

    mock_stream = MagicMock(return_value=f"sync complete\n{EXIT_MARKER}0\n")

    with patch("kubernetes.stream.stream", mock_stream):
        await adapter.sync_session_storage(
            session_id=42,
            pod_name="bioaf-notebook-42",
            namespace="bioaf-notebooks",
            gcs_prefix="gs://bioaf-working/notebooks/42/",
            # The session's recorded identity (its cluster instance and Pod UID): a command needs it.
            workload=recorded(notebook_workload(42, 7, "jupyter")).model_copy(update={"cluster_instance": INSTANCE}),
        )

    mock_stream.assert_called_once()
    call_str = str(mock_stream.call_args)
    assert "bioaf-notebook-42" in call_str
    assert "bioaf-notebooks" in call_str
    # The sidecar holds the storage CLI; an unnamed exec is refused for a two-container Pod.
    assert mock_stream.call_args.kwargs["container"] == "gcs-sync"


@pytest.mark.asyncio
async def test_sync_session_storage_local_mode_is_noop(mode_adapter_factory):
    """In local mode there is no pod to exec into; the sync is skipped."""
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider

    adapter = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.LOCAL)
    adapter._get_k8s_core_client = MagicMock(side_effect=AssertionError("should not touch K8s"))

    await adapter.sync_session_storage(session_id=1, pod_name="p", namespace="n", gcs_prefix="gs://x/")


@pytest.mark.asyncio
async def test_base_sync_session_storage_is_noop():
    """A backend without live exec inherits the no-op default (no raise)."""
    from app.adapters.base import NotebookProvider
    from tests.support.bare_providers import bare

    provider = bare(NotebookProvider)
    assert await provider.sync_session_storage("123", pod_name="p", gcs_prefix="gs://x/") is None  # type: ignore[func-returns-value]
