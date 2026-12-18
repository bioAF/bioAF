"""Compute teardown removes the viewers' load balancers while EKS still exists (step 10, stage 7).

The AWS teardown failure (dec-sec step 04): each viewer's LoadBalancer Service owns a classic ELB and a
security group only the in-cluster controller removes; destroying EKS first left both behind and
blocked VPC deletion. Now an accepted compute teardown whose checked destroy plan deletes the EKS
cluster first removes exactly those Services (verified labels, selector and live UID) and waits until
the API server confirms each is gone, re-reading the cluster's own listing so a late create is caught.
Deployments and publication status are untouched. If any Service cannot be verified or removed in
time, Terraform is not started: no launch is recorded, nothing is orphaned, and the teardown can be
retried. GCP's destroy sequence is unchanged.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.models import ResourceRelease, ViewerRelease, ViewerService
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.services import cellxgene_service as svc
from app.services.cellxgene_service import ViewerListenerCleanupIncomplete, release_viewer_listeners
from app.services.terraform_cloud import AwsTerraformCloud, GcpTerraformCloud
from app.services.terraform_executor import TerraformExecutor

ABSENT = ResourceRelease(state="absent")


def _svc(pub, *, attempt=None, kind="LoadBalancer", selector=None, uid=None):
    return ViewerService(
        name=f"cellxgene-{pub}",
        uid=uid or f"svc-{pub}",
        service_type=kind,
        publication_id=pub,
        attempt=attempt,
        organization_id=None,
        selector={"app": f"cellxgene-{pub}"} if selector is None else selector,
    )


class FakeCluster:
    """``listings`` is what each successive listing returns; a release records the workload it got."""

    def __init__(self, listings, *, release=None):
        self.listings = list(listings)
        self.released = []
        self.release = release or ViewerRelease(deployment=ABSENT, service=ABSENT)

    async def list_viewer_services(self):
        return self.listings.pop(0) if self.listings else []

    async def release_viewer(self, workload, *, service_only=False):
        assert service_only is True  # the Deployment is left to the cluster's destruction
        self.released.append(workload)
        return self.release


@pytest.fixture
def factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False)


async def _run(cluster, factory, **kw):
    with patch.object(svc, "get_cellxgene_adapter", return_value=cluster):
        return await release_viewer_listeners(factory, poll_seconds=0, **kw)


@pytest.mark.asyncio
async def test_each_verified_service_is_removed_and_confirmed_and_progress_recorded(session, admin_user, factory):
    record = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=7,
        attempt="a7",
        namespace="bioaf-cellxgene",
        deployment_name="cellxgene-7",
        service_name="cellxgene-7",
        service_uid="old-uid",
        state="serving",
    )
    session.add(record)
    await session.commit()
    cluster = FakeCluster([[_svc(7, attempt="a7", uid="live-uid"), _svc(8)], []])
    assert await _run(cluster, factory) == 2
    by_pub = {w.publication_id: w for w in cluster.released}
    assert by_pub[7].attempt == "a7" and by_pub[7].service_uid == "live-uid"
    assert by_pub[8].attempt is None and by_pub[8].service_uid == "svc-8"  # verified legacy ownership
    await session.refresh(record)
    assert record.state == "serving"  # the workflow is untouched
    assert (record.observation or {})["teardown"]["service"] == "absent"


@pytest.mark.asyncio
async def test_a_service_created_late_is_found_by_the_next_listing(factory):
    cluster = FakeCluster([[_svc(1)], [_svc(2)], []])
    assert await _run(cluster, factory) == 2


@pytest.mark.asyncio
async def test_a_cluster_ip_or_notebook_service_is_not_a_viewer_listener(factory):
    cluster = FakeCluster([[_svc(1, kind="ClusterIP")]])
    assert await _run(cluster, factory) == 0
    assert cluster.released == []


@pytest.mark.parametrize(
    "found",
    [_svc(1, selector={"app": "something-else"}), ViewerService(name="mystery", service_type="LoadBalancer")],
    ids=["foreign selector", "no publication label"],
)
@pytest.mark.asyncio
async def test_an_unverifiable_listener_stops_the_teardown_and_is_left_alone(factory, found):
    cluster = FakeCluster([[found]])
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)
    assert cluster.released == []


@pytest.mark.asyncio
async def test_a_namesake_found_at_release_stops_the_teardown(factory):
    blocked = ViewerRelease(deployment=ABSENT, service=ResourceRelease(state="blocked"))
    cluster = FakeCluster([[_svc(1)]], release=blocked)
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)


@pytest.mark.asyncio
async def test_a_listener_still_present_at_the_deadline_stops_the_teardown(factory):
    terminating = ViewerRelease(deployment=ABSENT, service=ResourceRelease(state="terminating"))
    cluster = FakeCluster([[_svc(1)]] * 50, release=terminating)
    with pytest.raises(ViewerListenerCleanupIncomplete, match="not confirmed removed"):
        await _run(cluster, factory, deadline_seconds=0)


def _plan(*types_actions):
    return {"resource_changes": [{"type": t, "change": {"actions": [a]}} for t, a in types_actions]}


@pytest.mark.parametrize(
    "plan,called",
    [
        (_plan(("aws_eks_cluster", "delete"), ("aws_vpc", "delete")), True),
        (_plan(("aws_vpc", "delete")), False),  # a retry whose cluster is already gone
        (_plan(("aws_eks_cluster", "update")), False),
    ],
    ids=["destroys the cluster", "cluster already gone", "not a destroy"],
)
@pytest.mark.asyncio
async def test_aws_releases_listeners_only_when_the_checked_plan_destroys_the_cluster(plan, called):
    release = AsyncMock(return_value=0)
    with patch("app.services.cellxgene_service.release_viewer_listeners", release):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(None, "compute", {}, plan)
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(None, "storage", {}, plan)
    assert release.await_count == (1 if called else 0)


@pytest.mark.asyncio
async def test_gcp_keeps_its_destroy_sequence():
    release = AsyncMock()
    with patch("app.services.cellxgene_service.release_viewer_listeners", release):
        await GcpTerraformCloud.__new__(GcpTerraformCloud).before_destroy_apply(
            None, "compute", {}, _plan(("google_container_cluster", "delete"))
        )
    release.assert_not_awaited()


async def _teardown(session, db_engine, admin_user, hook):
    """Run the compute destroy inside an accepted operation with ``hook`` as the cloud's pre-destroy step."""
    from app.services import infrastructure_operations as ops
    from tests.test_terraform_operations import _hook, _process, _seed, _terraform

    user_id = await _seed(session)
    await session.commit()
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    seen = {"events": [], "process_created": 0}
    process = _process([json.dumps({"type": "planned_change", "@message": "x"}), _hook("apply_complete", "a.one")])

    async def body(handle):
        async with factory() as bg:
            with _terraform(process), patch.object(GcpTerraformCloud, "before_destroy_apply", hook):
                async for event in TerraformExecutor.run_destroy(bg, user_id, "compute"):
                    seen["events"].append(event)
                await bg.commit()
        return ops.succeeded()

    await ops.run_operation(op_id, body)
    async with factory() as other:
        launches = (
            await other.execute(
                text("SELECT terraform_launches FROM infrastructure_operations WHERE id = :o"), {"o": op_id}
            )
        ).scalar_one()
    return seen, launches


@pytest.mark.asyncio
async def test_an_incomplete_listener_cleanup_starts_no_terraform_and_records_no_launch(session, db_engine, admin_user):
    hook = AsyncMock(side_effect=ViewerListenerCleanupIncomplete("cellxgene-1 not confirmed removed"))
    with patch("asyncio.create_subprocess_exec") as spawn:
        seen, launches = await _teardown(session, db_engine, admin_user, hook)
    hook.assert_awaited_once()
    last = seen["events"][-1]
    assert last.event_type == "apply_error" and last.extra == {"terraform_started": False}
    assert not launches
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_the_listener_cleanup_runs_after_the_plan_and_before_the_launch(session, db_engine, admin_user):
    from app.services import infrastructure_operations as ops

    observed = {}
    real_record = ops.record_terraform_launch
    order = []

    async def recording(*a, **k):
        order.append("launch")
        return await real_record(*a, **k)

    async def ordered_hook(self, session_, module_name, config, plan):
        order.append("listeners")
        observed["plan"] = plan

    with patch.object(ops, "record_terraform_launch", recording):
        seen, launches = await _teardown(session, db_engine, admin_user, ordered_hook)
    assert order == ["listeners", "launch"]
    assert observed["plan"] == {"resource_changes": []}
    assert seen["events"][-1].event_type == "apply_complete"


@pytest.mark.asyncio
async def test_teardown_logs_no_orphaned_cluster_when_terraform_never_started(session, admin_user):
    from app.services import stack_deployment
    from app.services.terraform_stream import TerraformProgressEvent

    async def destroy(*_a, **_k):
        yield TerraformProgressEvent(event_type="apply_error", message="listeners", extra={"terraform_started": False})

    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('compute_deployed', 'true'), ('gke_cluster_name', 'bioaf-x') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()
    with (
        patch.object(stack_deployment, "_run_destroy", destroy),
        patch.object(stack_deployment.OrphanedResourceService, "log_resource", AsyncMock()) as orphan,
    ):
        events = [e async for e in stack_deployment.teardown_stack(session, admin_user.id)]
    assert events[-1].event_type == "stack_error"
    orphan.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_owed_notebook_save_survives_a_teardown_that_clears_the_cluster(
    session, admin_user, mode_adapter_factory
):
    """Teardown clears the cluster identity; a session that still owes its save is deferred, never cleared,
    so the owed save stays visible (and is reported as lost if the Pod went with the cluster)."""
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_service import terminate_verified
    from app.settings_contract import ComputeMode

    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=1,
        memory_gb=2,
        status="stopped",
        compute_job_ref="bioaf-notebook-x",
        k8s_pod_name="bioaf-notebook-x",
        k8s_namespace="bioaf-notebooks",
        provider_metadata={
            "pod_name": "bioaf-notebook-x",
            "namespace": "bioaf-notebooks",
            "lifecycle": {
                "reserved_at": "2026-12-17T00:00:00+00:00",
                "cluster": "123/us-west-1/bioaf",
                "cleanup": {"save_outputs": True},
            },
        },
    )
    session.add(ns)
    await session.commit()
    adapter = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    adapter.workload_cluster = AsyncMock(return_value=None)  # the teardown cleared the cluster settings
    adapter.terminate_session = AsyncMock()
    await terminate_verified(session, ns, adapter, ran=True)
    await session.commit()
    adapter.terminate_session.assert_not_awaited()
    cleanup = (ns.provider_metadata or {})["lifecycle"]["cleanup"]
    assert cleanup["save_outputs"] is True and cleanup["state"] == "pending"
