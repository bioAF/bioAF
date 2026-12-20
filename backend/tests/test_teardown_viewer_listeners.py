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

from app.adapters.kubernetes.connection import GkeConnection
from app.adapters.models import ResourceRelease, ViewerRelease, ViewerService
from app.models.cellxgene_publication import CellxgenePublication
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.services import cellxgene_service as svc
from app.services.cellxgene_service import ViewerListenerCleanupIncomplete, release_viewer_listeners
from app.services.terraform_cloud import AwsTerraformCloud, GcpTerraformCloud
from app.services.terraform_executor import TerraformExecutor
from tests.support.notebook_stop import stop_and_verify

ABSENT = ResourceRelease(state="absent")
# The cluster the destroy plans below delete (its endpoint and CA), and its instance fingerprint.
ENDPOINT, CA = "https://eks.example", "Q0EtZGF0YQ=="
EKS_INSTANCE = GkeConnection.instance_of(ENDPOINT, CA)


def _svc(pub, *, attempt=None, kind="LoadBalancer", selector=None, uid=None):
    return ViewerService(
        name=f"cellxgene-{pub}",
        uid=uid or f"svc-{pub}",
        service_type=kind,
        publication_id=pub,
        attempt=attempt,
        organization_id=None,
        selector={"app": f"cellxgene-{pub}"} if selector is None else selector,
        # As the provider reports it: whether the selector chooses exactly this publication's viewer.
        selects_viewer=selector is None or selector == {"app": f"cellxgene-{pub}"},
    )


class FakeCluster:
    """``listings`` is what each successive listing returns; a release records the workload it got."""

    def __init__(self, listings, *, release=None, instance: str | None = "instance-a", listed_on=None):
        self.listings = list(listings)
        self.released = []
        self.release = release or ViewerRelease(deployment=ABSENT, service=ABSENT)
        self.instance = instance  # the cluster instance the adapter's client targets (None: unreadable)
        self.listed_on = listed_on  # the cluster an inventory describes (default: the targeted one)
        self.expected = []

    async def workload_cluster_instance(self):
        return self.instance

    async def list_viewer_services(self, *, expected_instance=None):
        from app.adapters.models import ViewerInventory

        self.expected.append(expected_instance)
        if getattr(self, "_relist", False):
            # The teardown lists a non-empty inventory again under the publications' locks before recording it: the
            # same pass, the cluster unchanged in between.
            self._relist = False
            services = self.current
        else:
            services = self.listings.pop(0) if self.listings else []
            self._relist = any(s.service_type == "LoadBalancer" for s in services)
        self.current = services
        return ViewerInventory(cluster_instance=self.listed_on or self.instance, services=services)

    async def read_viewer_identity(self, workload):
        """Identity discovery on the requested cluster: the listed Service under the viewer's name is its own (as
        the provider's Service rule would find it); no Deployment or key Secret is left there."""
        from app.adapters.models import ViewerIdentityRead, ViewerObjectRead

        found = next((s for s in getattr(self, "current", []) if s.name == workload.service_name), None)
        service = ViewerObjectRead(state="owned", uid=found.uid) if found else ViewerObjectRead(state="absent")
        absent = ViewerObjectRead(state="absent")
        return ViewerIdentityRead(
            cluster_instance=workload.cluster_instance, deployment=absent, service=service, key_secret=absent
        )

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


async def _vouch(session, admin_user, *pub_ids):
    """Publication rows that vouch for Services from before attempt records (independent evidence)."""
    from app.models.file import File

    f = File(
        organization_id=admin_user.organization_id, storage_uri="gs://b/x.h5ad", filename="x.h5ad", file_type="h5ad"
    )
    session.add(f)
    await session.flush()
    for pub_id in pub_ids:
        session.add(
            CellxgenePublication(
                id=pub_id,
                organization_id=admin_user.organization_id,
                file_id=f.id,
                dataset_name="Old",
                status="published",
            )
        )
    await session.commit()


@pytest.mark.asyncio
async def test_each_verified_service_is_removed_and_confirmed_and_progress_recorded(session, admin_user, factory):
    record = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=7,
        attempt="a7",
        cluster_instance="instance-a",  # complete evidence: instance and Service UID (third review)
        namespace="bioaf-cellxgene",
        deployment_name="cellxgene-7",
        service_name="cellxgene-7",
        service_uid="svc-uid-7",
        state="serving",
    )
    session.add(record)
    await session.commit()
    await _vouch(session, admin_user, 8)
    cluster = FakeCluster([[_svc(7, attempt="a7", uid="svc-uid-7"), _svc(8)], []])
    cluster.workload_cluster_instance = AsyncMock(return_value="instance-a")
    assert await _run(cluster, factory) == 2
    by_pub = {w.publication_id: w for w in cluster.released}
    assert by_pub[7].attempt == "a7" and by_pub[7].service_uid == "svc-uid-7"  # the recorded identity, as is
    assert by_pub[8].attempt is None and by_pub[8].service_uid == "svc-8"  # vouched for by its publication
    await session.refresh(record)
    assert record.state == "serving"  # the workflow is untouched
    assert (record.observation or {})["teardown"]["service"] == "absent"


@pytest.mark.asyncio
async def test_a_legacy_service_nothing_vouches_for_stops_the_teardown(factory):
    cluster = FakeCluster([[_svc(99)]])
    with pytest.raises(ViewerListenerCleanupIncomplete, match="vouches"):
        await _run(cluster, factory)
    assert cluster.released == []


@pytest.mark.asyncio
async def test_a_service_listed_on_a_later_pass_is_released_too(session, admin_user, factory):
    await _vouch(session, admin_user, 1, 2)
    cluster = FakeCluster([[_svc(1)], [_svc(2)], []])
    assert await _run(cluster, factory) == 2


@pytest.mark.asyncio
async def test_a_publish_after_the_final_inventory_creates_nothing(session, admin_user, factory):
    """An empty inventory followed by a delayed create: creation stays closed until the teardown ends."""
    from app.adapters.models import CellxgeneInstance, ServiceState
    from app.models.file import File
    from app.services.cellxgene_service import CellxgeneService, reopen_viewer_creation

    cluster = FakeCluster([[]])
    assert await _run(cluster, factory) == 0
    f = File(
        organization_id=admin_user.organization_id, storage_uri="gs://b/y.h5ad", filename="y.h5ad", file_type="h5ad"
    )
    session.add(f)
    await session.commit()
    deploy = AsyncMock(return_value=CellxgeneInstance(publication_id=0, status=ServiceState.STARTING))
    # The declared CellxgeneProvider surface this path uses (the instance read is part of the contract).
    adapter = type("A", (), {"deploy": deploy, "workload_cluster_instance": AsyncMock(return_value="instance-a")})()
    with (
        patch.object(svc, "get_cellxgene_adapter", return_value=adapter),
        patch.object(svc, "_dataset_version", AsyncMock(return_value="generation:1")),
        patch("app.runtime.require_admission"),
    ):
        pub = await CellxgeneService.publish_dataset(
            session, admin_user.organization_id, admin_user.id, f.id, None, "DS"
        )
        await session.commit()
        assert pub.status == "failed"
        deploy.assert_not_awaited()
        await reopen_viewer_creation(factory)
        pub2 = await CellxgeneService.publish_dataset(
            session, admin_user.organization_id, admin_user.id, f.id, None, "DS"
        )
        await session.commit()
    deploy.assert_awaited_once()
    assert pub2.status == "publishing"


@pytest.mark.asyncio
async def test_closing_creation_waits_for_a_create_in_flight(session, admin_user, factory):
    """A create holding the gate is finished before the teardown's inventory starts."""
    import asyncio

    from sqlalchemy import func, select

    from app.services.cellxgene_service import _CREATION_LOCK, close_viewer_creation

    async with factory() as publisher:
        await publisher.execute(select(func.pg_advisory_xact_lock_shared(_CREATION_LOCK)))
        closing = asyncio.create_task(close_viewer_creation(factory))
        await asyncio.sleep(0.3)
        assert not closing.done()  # still waiting for the in-flight create
        await publisher.commit()
    await asyncio.wait_for(closing, 5)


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
async def test_a_namesake_found_at_release_stops_the_teardown(session, admin_user, factory):
    await _vouch(session, admin_user, 1)
    blocked = ViewerRelease(deployment=ABSENT, service=ResourceRelease(state="blocked"))
    cluster = FakeCluster([[_svc(1)]], release=blocked)
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)


@pytest.mark.asyncio
async def test_a_listener_still_present_at_the_deadline_stops_the_teardown(session, admin_user, factory):
    await _vouch(session, admin_user, 1)
    terminating = ViewerRelease(deployment=ABSENT, service=ResourceRelease(state="terminating"))
    cluster = FakeCluster([[_svc(1)]] * 50, release=terminating)
    with pytest.raises(ViewerListenerCleanupIncomplete, match="not confirmed removed"):
        await _run(cluster, factory, deadline_seconds=0)


def _plan(*types_actions, name="bioaf-eks", endpoint=ENDPOINT, ca=CA):
    before = {"name": name, "endpoint": endpoint, "certificate_authority": [{"data": ca}]}
    return {"resource_changes": [{"type": t, "change": {"actions": [a], "before": before}} for t, a in types_actions]}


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
    config = {"gke_cluster_name": "bioaf-eks"}
    with patch("app.services.cellxgene_service.release_viewer_listeners", release):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(None, "compute", config, plan)
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(None, "storage", config, plan)
    assert release.await_count == (1 if called else 0)


@pytest.mark.asyncio
async def test_a_plan_for_another_cluster_releases_nothing():
    release = AsyncMock(return_value=0)
    with (
        patch("app.services.cellxgene_service.release_viewer_listeners", release),
        pytest.raises(ViewerListenerCleanupIncomplete),
    ):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(
            None,
            "compute",
            {"gke_cluster_name": "bioaf-eks"},
            _plan(("aws_eks_cluster", "delete"), name="someone-else"),
        )
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_creation_reopens_when_the_destroy_ends():
    reopen = AsyncMock()
    with patch("app.services.cellxgene_service.reopen_viewer_creation", reopen):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).after_destroy(None, "compute", succeeded=False)
    reopen.assert_awaited_once()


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
    await stop_and_verify(session, ns, adapter)
    await session.commit()
    adapter.terminate_session.assert_not_awaited()
    cleanup = (ns.provider_metadata or {})["lifecycle"]["cleanup"]
    assert cleanup["save_outputs"] is True and cleanup["state"] == "pending"


class _AwsModel:
    """EKS, its viewer Services, and the classic ELB and security group the in-cluster controller owns.

    The controller removes a Service's ELB and security group only while the cluster exists; destroying
    EKS first strands them, and the VPC delete then fails (the dec-sec step 04 finding).
    """

    def __init__(self, pub_ids):
        self.cluster = True
        self.services = {f"cellxgene-{p}": {"pub": p, "elb": f"elb-{p}", "sg": f"sg-{p}"} for p in pub_ids}
        self.elbs = {s["elb"] for s in self.services.values()}
        self.sgs = {s["sg"] for s in self.services.values()}
        self.deleting: set[str] = set()

    # the viewer adapter's surface
    async def workload_cluster_instance(self):
        return EKS_INSTANCE if self.cluster else None  # readable while the cluster exists

    async def list_viewer_services(self, *, expected_instance=None):
        from app.adapters.models import ViewerInventory

        services = await self._listing()
        return ViewerInventory(cluster_instance=EKS_INSTANCE if self.cluster else None, services=services)

    async def _listing(self):
        # Each listing is a controller step: a Service being deleted loses its ELB and SG, then goes.
        for name in list(self.deleting):
            if self.cluster:
                svc = self.services.pop(name)
                self.elbs.discard(svc["elb"])
                self.sgs.discard(svc["sg"])
                self.deleting.discard(name)
        return [_svc(s["pub"], uid=f"svc-{s['pub']}") for s in self.services.values()]

    async def read_viewer_identity(self, workload):
        """Identity discovery: the listed Service under the viewer's name is its own."""
        from app.adapters.models import ViewerIdentityRead, ViewerObjectRead

        found = self.services.get(workload.service_name)
        absent = ViewerObjectRead(state="absent")
        service = ViewerObjectRead(state="owned", uid=f"svc-{found['pub']}") if found else absent
        return ViewerIdentityRead(
            cluster_instance=workload.cluster_instance, deployment=absent, service=service, key_secret=absent
        )

    async def release_viewer(self, workload, *, service_only=False):
        self.deleting.add(workload.service_name)
        return ViewerRelease(deployment=ABSENT, service=ResourceRelease(state="terminating"))

    # Terraform's destroy of the compute module
    def destroy(self):
        self.cluster = False
        if self.elbs or self.sgs:
            raise RuntimeError(f"DependencyViolation: VPC has dependencies {sorted(self.elbs | self.sgs)}")
        return "vpc deleted"


@pytest.mark.asyncio
async def test_the_viewer_load_balancers_go_before_eks_so_the_vpc_delete_succeeds(session, admin_user, factory):
    await _vouch(session, admin_user, 1, 2)
    aws = _AwsModel([1, 2])
    plan = _plan(("aws_eks_cluster", "delete"), ("aws_vpc", "delete"))
    with (
        patch.object(svc, "get_cellxgene_adapter", return_value=aws),
        patch("asyncio.sleep", AsyncMock()),  # the controller's steps happen between listings
        patch("app.database.async_session_factory", factory),
    ):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(
            None, "compute", {"gke_cluster_name": "bioaf-eks"}, plan
        )
    assert not aws.elbs and not aws.sgs
    assert aws.destroy() == "vpc deleted"


def test_destroying_eks_first_strands_the_load_balancers():
    """The ordering the hook fixes: without it the VPC delete fails."""
    aws = _AwsModel([1])
    with pytest.raises(RuntimeError, match="DependencyViolation"):
        aws.destroy()


@pytest.mark.asyncio
async def test_a_teardown_cancelled_during_listener_cleanup_reopens_viewer_creation(session, db_engine, admin_user):
    import asyncio

    hook = AsyncMock(side_effect=asyncio.CancelledError())
    after = AsyncMock()
    with patch.object(GcpTerraformCloud, "after_destroy", after), patch("asyncio.create_subprocess_exec") as spawn:
        try:
            await _teardown(session, db_engine, admin_user, hook)
        except asyncio.CancelledError:
            pass
    hook.assert_awaited_once()
    after.assert_awaited_once()
    assert after.await_args.kwargs["succeeded"] is False
    spawn.assert_not_called()


@pytest.mark.parametrize("legacy_uid", [None, "svc-legacy"], ids=["modern record only", "legacy record uid too"])
@pytest.mark.asyncio
async def test_a_service_without_an_attempt_label_is_refused_when_a_recorded_attempt_differs(
    session, admin_user, factory, legacy_uid
):
    """Fourth review: a missing attempt label fell back to legacy vouching despite a modern record."""
    await _vouch(session, admin_user, 10)
    session.add(
        CellxgeneViewerWorkload(
            organization_id=admin_user.organization_id,
            publication_id=10,
            attempt="a10",
            cluster_instance="instance-a",
            namespace="bioaf-cellxgene",
            deployment_name="cellxgene-10",
            service_name="cellxgene-10",
            service_uid="svc-recorded",
            state="serving",
        )
    )
    if legacy_uid:
        session.add(
            CellxgeneViewerWorkload(
                organization_id=admin_user.organization_id,
                publication_id=10,
                attempt="legacy",
                namespace="bioaf-cellxgene",
                deployment_name="cellxgene-10",
                service_name="cellxgene-10",
                service_uid=legacy_uid,
                state="retained",
            )
        )
    await session.commit()
    cluster = FakeCluster([[_svc(10, uid="svc-replacement")], []])  # no attempt label, another UID
    cluster.workload_cluster_instance = AsyncMock(return_value="instance-a")
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)
    assert cluster.released == []


@pytest.mark.asyncio
async def test_a_legacy_teardown_records_the_identity_it_released_and_a_retry_refuses_a_replacement(
    session, admin_user, factory
):
    """Fifth review: no legacy record was kept, and a retry deleted a Service with another UID."""
    from sqlalchemy import select

    await _vouch(session, admin_user, 11)
    first = FakeCluster([[_svc(11, uid="svc-original")], []])
    first.workload_cluster_instance = AsyncMock(return_value="instance-a")
    assert await _run(first, factory) == 1
    async with factory() as db:
        legacy = (
            await db.execute(
                select(CellxgeneViewerWorkload).where(
                    CellxgeneViewerWorkload.publication_id == 11, CellxgeneViewerWorkload.attempt == "legacy"
                )
            )
        ).scalar_one()
        assert (legacy.service_uid, legacy.cluster_instance) == ("svc-original", "instance-a")

    retry = FakeCluster([[_svc(11, uid="svc-replacement")], []])
    retry.workload_cluster_instance = AsyncMock(return_value="instance-a")
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(retry, factory)
    assert retry.released == []


@pytest.mark.asyncio
async def test_a_noncanonical_service_name_is_refused(session, admin_user, factory):
    from app.adapters.models import ViewerService

    await _vouch(session, admin_user, 12)
    odd = ViewerService(
        name="not-cellxgene-12",
        uid="svc-12",
        service_type="LoadBalancer",
        publication_id=12,
        attempt=None,
        organization_id=None,
        selector={"app": "cellxgene-12"},
        selects_viewer=True,
    )
    cluster = FakeCluster([[odd], []])
    cluster.workload_cluster_instance = AsyncMock(return_value="instance-a")
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)
    assert cluster.released == []


@pytest.mark.asyncio
async def test_a_legacy_release_carries_the_cluster_instance_it_verified(session, admin_user, factory):
    """Sixth review: the instance was recorded but left out of the workload, so the adapter could not refuse
    a changed cluster at the delete."""
    await _vouch(session, admin_user, 13)
    cluster = FakeCluster([[_svc(13, uid="svc-13")], []])
    cluster.workload_cluster_instance = AsyncMock(return_value="instance-a")
    assert await _run(cluster, factory) == 1
    [workload] = cluster.released
    assert workload.cluster_instance == "instance-a" and workload.service_uid == "svc-13"


@pytest.mark.asyncio
async def test_a_legacy_service_is_refused_when_the_current_cluster_cannot_be_confirmed(session, admin_user, factory):
    await _vouch(session, admin_user, 14)
    cluster = FakeCluster([[_svc(14, uid="svc-14")], []], instance=None)  # no readable cluster instance
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory)
    assert cluster.released == []


# -- amendment step 5: the inventory is bound to the destroy plan's cluster ----------------------


@pytest.mark.asyncio
async def test_the_hook_binds_every_inventory_and_release_to_the_plans_cluster_instance():
    """The checked plan's cluster (its endpoint and CA) is the target every inventory and release is bound to."""
    from app.adapters.kubernetes.connection import GkeConnection

    release = AsyncMock(return_value=0)
    with patch("app.services.cellxgene_service.release_viewer_listeners", release):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(
            None, "compute", {"gke_cluster_name": "bioaf-eks"}, _plan(("aws_eks_cluster", "delete"))
        )
    assert release.await_args.kwargs["target_instance"] == GkeConnection.instance_of(ENDPOINT, CA)


@pytest.mark.asyncio
async def test_a_plan_that_does_not_identify_its_cluster_instance_releases_nothing():
    release = AsyncMock(return_value=0)
    with (
        patch("app.services.cellxgene_service.release_viewer_listeners", release),
        pytest.raises(ViewerListenerCleanupIncomplete),
    ):
        await AwsTerraformCloud.__new__(AwsTerraformCloud).before_destroy_apply(
            None, "compute", {"gke_cluster_name": "bioaf-eks"}, _plan(("aws_eks_cluster", "delete"), endpoint="")
        )
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_inventory_of_another_cluster_never_authorizes_the_destroy(factory):
    """An empty list proves nothing unless it describes the target cluster."""
    cluster = FakeCluster([[]], listed_on="other-instance")
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, factory, target_instance="instance-a")


@pytest.mark.asyncio
async def test_the_inventory_and_release_are_requested_for_the_target(session, admin_user, factory):
    await _vouch(session, admin_user, 15)
    cluster = FakeCluster([[_svc(15, uid="svc-15")], []])
    assert await _run(cluster, factory, target_instance="instance-a") == 1
    assert set(cluster.expected) == {"instance-a"}
    assert cluster.released[0].cluster_instance == "instance-a"
