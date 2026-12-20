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

from app.adapters.notebooks.kubernetes import notebook_workload
from tests.support.notebook_identity import INSTANCE, on_instance, recorded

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
    # Every destructive operation needs the session's recorded cluster: the client targets it.
    on_instance(provider)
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
    assert result["save_outcome"] == ("save_unknown" if mode == "raises" else "save_failed")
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
            workload=recorded(
                notebook_workload(42, 7, "jupyter", namespace="bioaf-notebooks", pod_name=POD)
            ).model_copy(update={"cluster_instance": INSTANCE}),
        )
    assert result["save_outcome"] == "save_failed"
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
            workload=recorded(
                notebook_workload(42, 7, "jupyter", namespace="bioaf-notebooks", pod_name=POD)
            ).model_copy(update={"cluster_instance": INSTANCE}),
        )


@pytest.mark.asyncio
async def test_a_denied_gcs_listing_keeps_the_pod(adapter):
    core = _owned()
    denied = "AccessDeniedException: 403 runner does not have storage.objects.list access\n" + f"{EXIT_MARKER}1\n"
    result = await _run_gcs(adapter, core, denied)
    assert result["save_outcome"] == "save_failed"
    assert core.deletes() == []


@pytest.mark.asyncio
async def test_an_empty_gcs_session_prefix_is_a_complete_empty_listing(adapter):
    core = _owned()
    empty = "CommandException: One or more URLs matched no objects.\n" + f"{EXIT_MARKER}1\n"
    result = await _run_gcs(adapter, core, empty)
    assert result["save_outcome"] == "confirmed"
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
    assert result["save_outcome"] == "confirmed"
    assert [f["gcs_uri"] for f in result["output_files"]] == ["gs://bioaf-working/sessions/42/outputs/plot.png"]


@pytest.mark.asyncio
async def test_a_pod_gone_before_its_owed_save_is_reported_not_counted_as_saved(adapter):
    """The Pod (the only copy of unsaved work) vanished: nothing can be saved now, and the outcome says so."""
    core = FakeCore(services=[notebook_service(42)])
    core.delete_is_immediate = True
    result, execs = await _terminate(adapter, core)
    assert execs == []
    assert result["save_outcome"] == "pod_gone"


@pytest.mark.asyncio
async def test_the_record_keeps_the_loss_visible(session, admin_user):
    from app.adapters.models import ServiceState, TerminationResult
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import record_outcome

    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=1,
        memory_gb=2,
        status="running",
        compute_job_ref="bioaf-notebook-x",
        provider_metadata={"lifecycle": {"cleanup": {"save_outputs": True}}},
    )
    session.add(ns)
    await session.commit()
    release = {"pod": {"state": "absent"}, "service": {"state": "absent"}}
    result = TerminationResult(
        status=ServiceState.STOPPED,
        release=release,
        saved=True,
        pod_gone_before_save=True,
    )
    # The one interpretation: an owed save whose Pod was gone before it ran (no confirmed save, no claim).
    from app.services.notebook_lifecycle import Ownership

    unclaimed = Ownership.unclaimed(ns, statuses=None)
    await record_outcome(session, ns, result, ran=True, save_confirmed=False, ownership=unclaimed)
    await session.commit()
    cleanup = (ns.provider_metadata or {})["lifecycle"]["cleanup"]
    assert cleanup["state"] == "complete"
    assert cleanup["work_lost"] == "the pod was gone before its work was saved"


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.asyncio
async def test_scripts_with_the_same_name_in_different_folders_keep_their_paths(adapter, kind, tmp_path):
    """The rendered script capture runs for real (stub CLIs): each script lands at scripts/<its path>."""
    import os
    import stat as stat_mod
    import subprocess

    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider

    cls = GcsStorageProvider if kind == "gcs" else S3StorageProvider
    storage = cls.__new__(cls)
    storage.list_objects = AsyncMock(return_value=[])
    core = _owned()
    adapter._get_k8s_core_client = lambda: core
    captured = []

    def stream(fn, **kw):
        command = kw.get("command") or []
        if "-maxdepth 3" in " ".join(command):
            captured.append(command)
        text = " ".join(command)
        if "gsutil ls" in text:
            return "CommandException: One or more URLs matched no objects.\n" + f"{EXIT_MARKER}1\n"
        return f"ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in text else "ok\n"

    scheme = "gs" if kind == "gcs" else "s3"
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch.object(cls, "cli_auth_command", lambda self, key: ""),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix=f"{scheme}://bioaf-working/notebooks/7/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
            workload=recorded(
                notebook_workload(42, 7, "jupyter", namespace="bioaf-notebooks", pod_name=POD)
            ).model_copy(update={"cluster_instance": INSTANCE}),
        )
    [command] = captured
    home = tmp_path / "home"
    for folder in ("a", "b"):
        (home / folder).mkdir(parents=True)
        (home / folder / "analysis.ipynb").write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "copies"
    for tool in ("gcloud", "aws"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
        stub.chmod(stub.stat().st_mode | stat_mod.S_IEXEC)
    script = command[2].replace("/home/jovyan", str(home))
    subprocess.run(["/bin/sh", "-c", script], env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}, check=True)
    copies = log.read_text()
    for folder in ("a", "b"):
        assert f"{scheme}://bioaf-working/sessions/42/scripts/{folder}/analysis.ipynb" in copies


@pytest.mark.asyncio
async def test_a_pod_replaced_while_saving_is_never_deleted(adapter):
    """Second review: the same labels on a replacement Pod are not this session's Pod (its recorded UID)."""
    from app.adapters.notebooks.kubernetes import notebook_workload

    core = FakeCore(pods=[notebook_pod(42, 7, uid="original-uid")], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    workload = notebook_workload(42, 7, "jupyter").model_copy(
        update={"pod_uid": "original-uid", "cluster_instance": INSTANCE}
    )

    def stream(fn, **kw):
        # The save is running when the Pod is replaced under the same name and labels.
        core.pods[POD] = notebook_pod(42, 7, uid="replacement-uid")
        command = " ".join(kw.get("command") or [])
        return f"ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in command else "ok\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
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
            workload=workload,
        )
    assert core.pods[POD].metadata.uid == "replacement-uid"  # never deleted
    assert not result.get("saved")  # third review: and never reported saved
    assert result["save_outcome"] == "pod_replaced"


@pytest.mark.asyncio
async def test_nothing_runs_in_a_pod_that_is_not_the_recorded_one(adapter):
    from app.adapters.notebooks.kubernetes import notebook_workload

    core = FakeCore(pods=[notebook_pod(42, 7, uid="replacement-uid")], services=[notebook_service(42)])
    workload = notebook_workload(42, 7, "jupyter").model_copy(
        update={"pod_uid": "original-uid", "cluster_instance": INSTANCE}
    )
    adapter._get_k8s_core_client = lambda: core
    with patch("kubernetes.stream.stream") as stream:
        await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            workload=workload,
        )
    stream.assert_not_called()
    assert core.deletes() == [] or all(kind != "pod" for _, kind, *_ in core.deletes())


@pytest.mark.parametrize("recorded_uid", ["original-uid", None], ids=["recorded uid", "no recorded uid"])
@pytest.mark.asyncio
async def test_no_command_runs_in_a_pod_replaced_mid_save_and_the_save_is_not_reported(adapter, recorded_uid):
    """Third review: after the first command the Pod is replaced; nothing else runs in it, nothing saved."""
    from app.adapters.notebooks.kubernetes import notebook_workload

    core = FakeCore(pods=[notebook_pod(42, 7, uid="original-uid")], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    workload = notebook_workload(42, 7, "jupyter").model_copy(
        update={"pod_uid": recorded_uid, "cluster_instance": INSTANCE}
    )
    execs: list[str] = []

    def stream(fn, **kw):
        execs.append(" ".join(kw.get("command") or []))
        core.pods[POD] = notebook_pod(42, 7, uid="replacement-uid")  # replaced during the first command
        command = " ".join(kw.get("command") or [])
        return f"ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in command else "ok\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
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
            workload=workload,
        )
    if recorded_uid is None:
        # Plan amendment step 3: with no recorded UID the Pod is not provably the session's (a workload is
        # strict): no command runs in it at all, and nothing is reported saved or deleted.
        assert execs == []
        assert not result.get("saved")
        assert core.pods[POD].metadata.uid == "original-uid"
        return
    assert len(execs) == 1  # the command already running when the Pod was replaced
    assert not result.get("saved")
    assert result["save_outcome"] == "pod_replaced"
    assert core.pods[POD].metadata.uid == "replacement-uid"
