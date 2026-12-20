"""cellxgene publications have a durable, restart-safe lifecycle owned by the service (step 10, stage 5).

Publish commits the publication and its workload record (attempt, cluster instance, names, deadlines,
dataset version) before anything is created, then records the cluster's UIDs. A scheduled pass
(``reconcile_viewers``) replaces the former in-process poll and keeps its startup budget, persisted:
ready with an address publishes; ready without one publishes after the address budget with no URL (as
before); not ready by the deadline fails and releases (the former poller's timeout and failure cases);
a failed release still records ``failed`` and is retried; a healthy viewer is never released. Every
transition is guarded, so a late readiness result never revives an unpublished viewer.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import CellxgeneInstance, ResourceRelease, ServiceState, ViewerObservation, ViewerRelease
from app.models.cellxgene_publication import CellxgenePublication
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.models.file import File
from app.services import cellxgene_service as svc
from app.services.cellxgene_service import CellxgeneService

ABSENT = ResourceRelease(state="absent")


class FakeViewers:
    """The cellxgene adapter's typed surface, scripted per test."""

    def __init__(self):
        self.observation = ViewerObservation(phase="starting")
        self.release = ViewerRelease(deployment=ABSENT, service=ABSENT)
        self.deploy_error = None
        self.release_error = None
        self.deployed: list = []
        self.released: list = []
        self.state_at_deploy = None

    async def workload_cluster_instance(self):
        return "instance-a"

    # Publications whose pre-upgrade (legacy) viewer Service exists on the cluster, as the inventory lists it.
    legacy_services: tuple = ()

    async def read_viewer_identity(self, workload):
        """The provider's identity read: a declared legacy viewer's Deployment and Service are found (owned)."""
        from app.adapters.models import ViewerIdentityRead, ViewerObjectRead

        absent = ViewerObjectRead(state="absent")
        if workload.attempt is None and workload.publication_id in self.legacy_services:
            pid = workload.publication_id
            return ViewerIdentityRead(
                cluster_instance=workload.cluster_instance,
                deployment=ViewerObjectRead(state="owned", uid=f"legacy-dep-{pid}"),
                service=ViewerObjectRead(state="owned", uid=f"legacy-svc-{pid}"),
                key_secret=absent,
            )
        return ViewerIdentityRead(
            cluster_instance=workload.cluster_instance, deployment=absent, service=absent, key_secret=absent
        )

    async def list_viewer_services(self, *, expected_instance=None):
        from app.adapters.models import ViewerInventory, ViewerService

        services = [
            ViewerService(
                name=f"cellxgene-{pid}",
                uid=f"legacy-svc-{pid}",
                service_type="LoadBalancer",
                publication_id=pid,
                selector={"app": f"cellxgene-{pid}"},
                selects_viewer=True,
            )
            for pid in self.legacy_services
        ]
        return ViewerInventory(cluster_instance=expected_instance, services=services)

    async def deploy(self, publication_id, storage_uri, dataset_name, *, workload=None):
        self.deployed.append(workload)
        if self.on_deploy:
            await self.on_deploy(workload)
        if self.deploy_error:
            raise self.deploy_error
        return CellxgeneInstance(
            publication_id=publication_id,
            status=ServiceState.STARTING,
            deployment_uid="dep-uid",
            service_uid="svc-uid",
        )

    on_deploy = None

    async def observe_viewer(self, workload):
        return self.observation

    async def release_viewer(self, workload, *, service_only=False):
        self.released.append(workload)
        if self.release_error:
            raise self.release_error
        return self.release


@pytest_asyncio.fixture
async def world(session, admin_user, db_engine):
    f = File(
        organization_id=admin_user.organization_id,
        storage_uri="gs://bioaf-results-test/x/data.h5ad",
        filename="data.h5ad",
        file_type="h5ad",
    )
    session.add(f)
    await session.commit()
    fake = FakeViewers()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with (
        patch.object(svc, "get_cellxgene_adapter", return_value=fake),
        # A known object version: publication needs version evidence (step 10 review).
        patch.object(svc, "_dataset_version", return_value="generation:1"),
        patch("app.runtime.require_admission"),
    ):
        yield {"fake": fake, "file": f.id, "org": admin_user.organization_id, "user": admin_user.id, "factory": factory}


async def _publish(session, world, **kw):
    pub = await CellxgeneService.publish_dataset(
        session,
        world["org"],
        world["user"],
        file_id=world["file"],
        experiment_id=kw.get("experiment_id"),
        dataset_name="DS",
    )
    await session.commit()
    return pub.id


async def _state(world, pub_id):
    async with world["factory"]() as db:
        pub = await db.get(CellxgenePublication, pub_id)
        rec = (
            (await db.execute(select(CellxgeneViewerWorkload).where(CellxgeneViewerWorkload.publication_id == pub_id)))
            .scalars()
            .all()
        )
        return pub, rec


async def _pass(world, *, at: datetime | None = None):
    return await CellxgeneService.reconcile_viewers(world["factory"], now=at)


def _later(minutes):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


@pytest.mark.asyncio
async def test_the_publication_and_its_attempt_are_committed_before_anything_is_created(session, world):
    seen = {}

    async def at_deploy(workload):
        async with world["factory"]() as db:
            rec = (
                await db.execute(
                    select(CellxgeneViewerWorkload).where(
                        CellxgeneViewerWorkload.publication_id == workload.publication_id
                    )
                )
            ).scalar_one()
            seen.update(state=rec.state, attempt=rec.attempt, instance=rec.cluster_instance)

    world["fake"].on_deploy = at_deploy
    pub_id = await _publish(session, world)
    assert seen["state"] == "creating" and seen["attempt"] and seen["instance"] == "instance-a"
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "publishing"
    assert (rec.state, rec.deployment_uid, rec.service_uid) == ("observing", "dep-uid", "svc-uid")
    assert world["fake"].deployed[0].attempt == rec.attempt


@pytest.mark.asyncio
async def test_a_foreign_experiment_or_deleted_file_is_refused_before_any_work(session, world, admin_user):
    from app.exceptions import NotFoundError
    from app.models.experiment import Experiment
    from app.models.organization import Organization

    foreign = Organization(name="Foreign", setup_complete=True)
    session.add(foreign)
    await session.flush()
    theirs = Experiment(name="Theirs", organization_id=foreign.id)
    session.add(theirs)
    await session.commit()
    with pytest.raises(Exception):
        await _publish(session, world, experiment_id=theirs.id)
    await session.rollback()

    f = await session.get(File, world["file"])
    f.deleted_at = datetime.now(timezone.utc)
    await session.commit()
    with pytest.raises(NotFoundError):
        await _publish(session, world)
    assert world["fake"].deployed == []


@pytest.mark.asyncio
async def test_a_ready_viewer_with_an_address_is_published_and_kept(session, world):
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="ready", address="1.2.3.4")
    await _pass(world)
    pub, [rec] = await _state(world, pub_id)
    assert (pub.status, pub.access_url) == ("published", "http://1.2.3.4:5005")
    assert rec.state == "serving" and rec.accessible is True
    await _pass(world, at=_later(60))
    assert world["fake"].released == []


@pytest.mark.asyncio
async def test_ready_without_an_address_waits_its_budget_then_publishes_without_a_url(session, world):
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="ready")
    await _pass(world)
    pub, _ = await _state(world, pub_id)
    assert pub.status == "publishing"
    await _pass(world, at=_later(9))
    pub, [rec] = await _state(world, pub_id)
    assert (pub.status, pub.access_url) == ("published", None)
    assert rec.accessible is False


@pytest.mark.asyncio
async def test_a_viewer_never_ready_by_its_deadline_fails_and_is_released(session, world):
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="starting", failure="image_pull", detail="ImagePullBackOff")
    await _pass(world)
    pub, _ = await _state(world, pub_id)
    assert pub.status == "publishing"
    await _pass(world, at=_later(6))
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed"
    assert rec.state == "releasing" and rec.cleanup_cause == "failed_launch"
    assert rec.observation["failure"] == "image_pull"
    await _pass(world, at=_later(7))
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "released" and world["fake"].released


@pytest.mark.asyncio
async def test_an_unreadable_cluster_does_not_fail_a_viewer_early(session, world):
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="unknown", detail="TimeoutError")
    await _pass(world, at=_later(2))
    pub, _ = await _state(world, pub_id)
    assert pub.status == "publishing"


@pytest.mark.asyncio
async def test_the_deadline_survives_a_restart(session, world):
    """The deadline is in the record: a new process (a fresh pass) does not reset it."""
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="starting")
    with patch.object(svc, "get_cellxgene_adapter", return_value=FakeViewers()):
        await CellxgeneService.reconcile_viewers(world["factory"], now=_later(6))
    pub, _ = await _state(world, pub_id)
    assert pub.status == "failed"


@pytest.mark.asyncio
async def test_a_failed_release_still_records_failed_and_is_retried(session, world):
    pub_id = await _publish(session, world)
    world["fake"].release = ViewerRelease(deployment=ResourceRelease(state="failed", detail="HTTP 500"), service=ABSENT)
    await _pass(world, at=_later(6))
    await _pass(world, at=_later(7))
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed" and rec.state == "releasing" and rec.attempts == 1
    world["fake"].release = ViewerRelease(deployment=ABSENT, service=ABSENT)
    await _pass(world, at=_later(8))
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "released"


@pytest.mark.asyncio
async def test_a_lost_launch_reply_is_released_after_its_ownership_is_checked(session, world):
    world["fake"].deploy_error = TimeoutError("create reply lost")
    pub_id = await _publish(session, world)
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed" and rec.state == "releasing"
    await _pass(world)
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "releasing"  # absent so far; a late create may still land (its window is open)
    await _pass(world, at=_later(90))
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "released"
    assert world["fake"].released[0].attempt == rec.attempt


@pytest.mark.asyncio
async def test_unpublish_records_the_cleanup_first_and_confirms_release(session, world):
    pub_id = await _publish(session, world)
    world["fake"].release = ViewerRelease(deployment=ResourceRelease(state="terminating"), service=ABSENT)
    pub = await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
    await session.commit()
    assert pub.status == "unpublished"
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "releasing" and rec.cleanup_cause == "unpublish"
    world["fake"].release = ViewerRelease(deployment=ABSENT, service=ABSENT)
    await _pass(world)
    _, [rec] = await _state(world, pub_id)
    assert rec.state == "released"


@pytest.mark.asyncio
async def test_a_late_readiness_result_never_revives_an_unpublished_viewer(session, world):
    pub_id = await _publish(session, world)
    await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
    await session.commit()
    # A record still observing when the unpublish landed (another worker's stale view).
    async with world["factory"]() as db:
        rec = (
            await db.execute(select(CellxgeneViewerWorkload).where(CellxgeneViewerWorkload.publication_id == pub_id))
        ).scalar_one()
        rec.state = "observing"
        await db.commit()
    world["fake"].observation = ViewerObservation(phase="ready", address="1.2.3.4")
    await _pass(world)
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "unpublished" and pub.access_url is None
    assert rec.state == "releasing"


@pytest.mark.asyncio
async def test_a_dataset_replaced_while_publishing_is_failed_and_released(session, world):
    with patch.object(svc, "_dataset_version", side_effect=["v1", "v2"]):
        pub_id = await _publish(session, world)
        world["fake"].observation = ViewerObservation(phase="ready", address="1.2.3.4")
        await _pass(world)
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed" and rec.cleanup_cause == "dataset_replaced"


@pytest.mark.asyncio
async def test_a_legacy_publication_is_released_by_its_verified_legacy_identity(session, world):
    pub = CellxgenePublication(
        organization_id=world["org"], file_id=world["file"], dataset_name="Old", status="published"
    )
    session.add(pub)
    await session.commit()
    world["fake"].legacy_services = (pub.id,)  # its viewer Service is on the current cluster
    await CellxgeneService.unpublish_dataset(session, world["org"], pub.id, world["user"])
    await session.commit()
    [released] = world["fake"].released
    assert released.attempt is None and released.deployment_name == f"cellxgene-{pub.id}"


@pytest.mark.asyncio
async def test_a_locked_record_is_skipped_by_a_concurrent_worker(session, world):
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="ready", address="1.2.3.4")
    async with world["factory"]() as holder:
        await holder.execute(
            select(CellxgeneViewerWorkload).where(CellxgeneViewerWorkload.publication_id == pub_id).with_for_update()
        )
        await _pass(world)
        pub, _ = await _state(world, pub_id)
        assert pub.status == "publishing"
        await holder.rollback()


@pytest.mark.asyncio
async def test_unpublish_keeps_its_response_when_the_release_fails(client, session, world, admin_token):
    """The wire contract is unchanged: DELETE answers ``unpublished`` even when the release failed and the
    publication reads ``failed`` (reproduction 4). The actual outcome is in the record and retried."""
    pub_id = await _publish(session, world)
    world["fake"].release_error = TimeoutError("delete timed out")
    response = await client.delete(f"/api/cellxgene/{pub_id}", headers={"Authorization": f"Bearer {admin_token}"})
    assert response.status_code == 200 and response.json() == {"status": "unpublished"}
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed" and rec.state == "releasing"


@pytest.mark.asyncio
async def test_disabling_the_component_never_drops_a_live_viewer_from_reconciliation(session, world):
    """Component state gates new publishes only; recorded viewers keep being observed and released."""
    pub_id = await _publish(session, world)
    world["fake"].observation = ViewerObservation(phase="starting")
    with patch("app.services.component_service.ComponentService.is_enabled", return_value=False):
        await _pass(world, at=_later(6))
        await _pass(world, at=_later(7))
    pub, [rec] = await _state(world, pub_id)
    assert pub.status == "failed" and rec.state == "released"
