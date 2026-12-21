"""One save-outcome contract for a notebook termination (review of ``0c0c3ca3``, finding 1).

The notebook BAL reports what happened (``TerminationResult.save_outcome``): it could not acquire a verified
client, could not verify ownership, the Pod was replaced, the save was attempted and failed, its outcome is unknown,
it was confirmed, the Pod was gone first, or none was owed. One application owner (``notebook_lifecycle.
record_outcome``) decides the consequences, retry accounting included: only a save that ran and was not confirmed
(failed or unknown) spends an attempt. The same failure has the same outcome on GKE and EKS.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import ResourceRelease, StoredObject, TerminationResult, WorkloadRelease
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service
from tests import test_notebook_terminate_safety
from tests.test_notebook_terminate_safety import POD, _shell_output
from tests.test_viewer_exposure import _backend

# The shared fixtures: the real notebook adapter and a configured working bucket.
adapter = test_notebook_terminate_safety.adapter
working_bucket = test_notebook_terminate_safety.working_bucket

pytestmark = pytest.mark.asyncio

BACKENDS = ["gke", "eks"]


def _storage(backend: str):
    scheme = "gs" if backend == "gke" else "s3"
    cli = "gsutil -m rsync -r" if backend == "gke" else "aws s3 sync"
    s = MagicMock()
    s.cli_auth_command.return_value = "activate" if backend == "gke" else ""
    s.build_uri.side_effect = lambda b, k: f"{scheme}://{b}/{k}"
    s.sync_out_command.side_effect = lambda d, prefix, **_: ["/bin/sh", "-c", f"{cli} {d} {prefix}"]
    s.cli_copy_out_file.side_effect = lambda local, uri: f"copy {local} {uri}"
    s.in_pod_listing_shell.return_value = None
    s.list_objects = AsyncMock(return_value=[])
    return s


async def _terminate(adapter, backend, core, *, stream=None, refresh=None, instance=None, **extra):
    """Session 42 (owner 7) terminated through the real adapter on ``backend``; returns (result, execs)."""
    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import INSTANCE, on_instance, recorded

    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter, instance or INSTANCE)
    adapter._get_api_client_async = refresh or AsyncMock()
    execs: list[str] = []

    def run(fn, **kw):
        command = " ".join(kw.get("command") or [])
        execs.append(command)
        return stream(command) if stream else _shell_output(command, 0)

    with (
        patch("app.platform.cloud_provider.backend_for", _backend(backend)),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage(backend)),
        patch("kubernetes.stream.stream", side_effect=run),
    ):
        result = await adapter.terminate_session(
            "42",
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/42/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            workload=recorded(notebook_workload(42, 7, "jupyter")).model_copy(update={"cluster_instance": INSTANCE}),
            **{"ran": True, **extra},
        )
    return result, execs


def _cluster(*, pod=True, errors=None):
    core = FakeCore(pods=[notebook_pod(42, 7)] if pod else [], services=[notebook_service(42)], errors=errors or {})
    core.delete_is_immediate = True
    return core


def _nonzero(command: str) -> str:
    from app.adapters.notebooks.kubernetes import EXIT_MARKER

    return f"denied\n{EXIT_MARKER}1\n" if "/outputs" in command else _shell_output(command, 0)


def _lost(command: str) -> str:
    if "/outputs" in command:
        raise TimeoutError("the exec stream timed out")
    return _shell_output(command, 0)


async def _saved_files_not_recorded(files, home_recovery_prefix=None):
    raise RuntimeError("database unavailable")


# -- the BAL reports what happened -----------------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "scenario,outcome,commands_run",
    [
        ("client refresh times out", "client_unavailable", False),
        ("client targets another cluster", "client_unavailable", False),
        ("ownership unreadable", "ownership_unverified", False),
        ("pod replaced", "pod_replaced", False),
        ("save exits non-zero", "save_failed", True),
        ("save result lost", "save_unknown", True),
        ("saved files not recorded", "save_unknown", True),
        ("saved", "confirmed", True),
        ("release fails after the save", "confirmed", True),
        ("pod gone first", "pod_gone", False),
        ("nothing owed", "not_owed", False),
    ],
)
async def test_the_bal_reports_each_save_outcome(adapter, backend, scenario, outcome, commands_run):
    kwargs: dict = {}
    core = _cluster()
    if scenario == "client refresh times out":
        kwargs["refresh"] = AsyncMock(side_effect=asyncio.TimeoutError("token refresh timed out"))
    elif scenario == "client targets another cluster":
        kwargs["instance"] = "instance-replacement"
    elif scenario == "ownership unreadable":
        core = _cluster(errors={("read", "pod", POD): 503})
    elif scenario == "pod replaced":
        core = FakeCore(pods=[notebook_pod(42, 7, uid="replacement")], services=[notebook_service(42)])
    elif scenario == "save exits non-zero":
        kwargs["stream"] = _nonzero
    elif scenario == "save result lost":
        kwargs["stream"] = _lost
    elif scenario == "saved files not recorded":
        kwargs["before_release"] = _saved_files_not_recorded
    elif scenario == "release fails after the save":
        core = _cluster(errors={("delete", "pod", POD): 500})
    elif scenario == "pod gone first":
        core = _cluster(pod=False)
    elif scenario == "nothing owed":
        kwargs["ran"] = False

    result, execs = await _terminate(adapter, backend, core, **kwargs)

    assert result.save_outcome == outcome, (result, execs)
    assert bool(execs) is commands_run, execs
    if outcome not in ("confirmed", "not_owed", "pod_gone"):
        assert ("delete", "pod", POD) not in [tuple(d[:3]) for d in core.deletes()], core.deletes()
    if scenario == "release fails after the save":
        assert result.release.pod.state != "absent"


# -- one application owner decides the consequences ------------------------------------------------------------------


def _kept():
    return WorkloadRelease(pod=ResourceRelease(state="failed"), service=ResourceRelease(state="failed"))


def _fake_adapter(outcome: str):
    async def terminate_session(session_id, **kw):
        if outcome == "confirmed":
            await kw["before_release"]([{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}])
            out = StoredObject(filename="a.csv", storage_uri="s3://w/a.csv", size_bytes=1)
            # The save is confirmed; the release then failed.
            return TerminationResult(save_outcome="confirmed", output_files=[out], release=_kept())
        if outcome == "raises":
            raise asyncio.TimeoutError("the call failed")
        return TerminationResult(save_outcome=outcome, release=_kept())

    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from tests.support.notebook_identity import INSTANCE
    from tests.test_notebook_lifecycle_state import CLUSTER

    a = MagicMock()
    a.manages_workloads = True
    a.terminate_session = terminate_session
    a.workload_cluster = AsyncMock(return_value=CLUSTER)
    a.workload_cluster_instance = AsyncMock(return_value=INSTANCE)
    a.resolve_workload = lambda row: KubernetesNotebookProvider.resolve_workload(MagicMock(is_local=False), row)
    return a


async def _seed_owed(session, admin_user, prior: int):
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    if prior:
        lifecycle = dict(ns.provider_metadata["lifecycle"])
        lifecycle["cleanup"] = {"state": "pending", "save_outputs": True, "save_attempts": prior}
        ns.provider_metadata = {**ns.provider_metadata, "lifecycle": lifecycle}
        await session.commit()
    return ns


# outcome -> (attempts added, save still owed)
CONSEQUENCES = {
    "client_unavailable": (0, True),
    "ownership_unverified": (0, True),
    "pod_replaced": (0, True),
    "save_failed": (1, True),
    "save_unknown": (1, True),
    "raises": (1, True),  # an exception escaping a backend: the save's outcome is unknown
    "confirmed": (0, False),
}


@pytest.mark.parametrize("prior", [0, 4])
@pytest.mark.parametrize("outcome", list(CONSEQUENCES))
async def test_one_owner_decides_each_outcomes_consequences(
    session,
    admin_user,
    db_engine,
    working_bucket,
    outcome,
    prior,
):
    from tests.support.notebook_stop import stop_and_settle
    from tests.test_notebook_lifecycle_state import _row

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed_owed(session, admin_user, prior)
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await stop_and_settle(db, row, adapter=_fake_adapter(outcome))
        await db.commit()
    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    added, owed = CONSEQUENCES[outcome]
    assert cleanup["save_outputs"] is owed, cleanup
    if owed:
        assert int(cleanup.get("save_attempts") or 0) == prior + added, cleanup
        assert cleanup["state"] == "pending", cleanup
    else:
        # Confirmed, then the release failed: no save is owed, the release still is.
        assert cleanup["state"] == "pending" and cleanup.get("save_confirmed") is True, cleanup
