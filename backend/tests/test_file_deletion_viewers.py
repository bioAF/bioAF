"""Deleting a File never stops its running viewer, and never loses track of it (step 10, stage 7).

File deletion frees the File's bytes and removes its publication rows, as before. In the same
transaction each publication's viewer record is kept (organization, publication, attempt, cluster
instance, namespace, names and UIDs), marked ``publication_deleted_at``; a serving or starting one
becomes ``retained``: inspection only, never cleaned up automatically (restarts included) and never
able to republish. An Unpublish already in progress still completes. A later compute teardown covers
the retained viewer's Service on its own authority.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import ResourceRelease, ViewerRelease, ViewerService
from app.models.cellxgene_publication import CellxgenePublication
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.models.file import File
from app.services import cellxgene_service as svc
from app.services.cellxgene_service import CellxgeneService, release_viewer_listeners
from app.services.file_service import FileService
from tests.support.object_store import recording_store

ABSENT = ResourceRelease(state="absent")


class _Viewers:
    def __init__(self):
        self.released = []
        self.listing = []

    async def release_viewer(self, workload, *, service_only=False):
        self.released.append((workload, service_only))
        return ViewerRelease(deployment=ABSENT, service=ABSENT)

    async def observe_viewer(self, workload):
        raise AssertionError("a retained viewer is never observed")

    async def list_viewer_services(self, *, expected_instance=None):
        from app.adapters.models import ViewerInventory

        # One pass's listing, listed again (unchanged) under the publications' locks before the teardown records it.
        if getattr(self, "_relist", None) is not None:
            listing, self._relist = self._relist, None
        else:
            listing, self.listing = self.listing, []
            self._relist = listing if any(s.service_type == "LoadBalancer" for s in listing) else None
        return ViewerInventory(cluster_instance=await self.workload_cluster_instance(), services=listing)

    async def workload_cluster_instance(self):
        return "inst"  # the cluster the retained viewer's record names


async def _published(session, admin_user, *, record_state="serving", status="published"):
    store = recording_store()
    uri = "gs://bioaf-raw-test/x/data.h5ad"
    store.put(uri, b"h5")
    f = File(organization_id=admin_user.organization_id, storage_uri=uri, filename="data.h5ad", file_type="h5ad")
    session.add(f)
    await session.flush()
    pub = CellxgenePublication(
        organization_id=admin_user.organization_id, file_id=f.id, dataset_name="DS", status=status
    )
    session.add(pub)
    await session.flush()
    rec = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=pub.id,
        attempt="a1",
        cluster_instance="inst",
        namespace="bioaf-cellxgene",
        deployment_name=f"cellxgene-{pub.id}",
        service_name=f"cellxgene-{pub.id}",
        deployment_uid="dep",
        service_uid="svc",
        state=record_state,
        cleanup_cause="unpublish" if record_state == "releasing" else None,
    )
    session.add(rec)
    await session.commit()
    return f.id, pub.id, rec.id, store


async def _delete(session, admin_user, file_id, store, viewers):
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=store),
        patch.object(svc, "get_cellxgene_adapter", return_value=viewers),
    ):
        await FileService.delete_file_record(session, file_id, admin_user.organization_id, admin_user.id)
        await session.commit()


@pytest.mark.asyncio
async def test_deleting_a_file_keeps_its_viewer_record_and_requests_nothing(session, admin_user, db_engine):
    file_id, pub_id, rec_id, store = await _published(session, admin_user)
    viewers = _Viewers()
    await _delete(session, admin_user, file_id, store, viewers)

    assert await session.get(CellxgenePublication, pub_id) is None
    rec = await session.get(CellxgeneViewerWorkload, rec_id, populate_existing=True)
    assert rec.state == "retained" and rec.publication_deleted_at is not None
    assert (rec.attempt, rec.cluster_instance, rec.deployment_uid, rec.service_uid) == ("a1", "inst", "dep", "svc")
    assert viewers.released == []

    # Restarts and passes never act on it, and nothing can republish it.
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(svc, "get_cellxgene_adapter", return_value=viewers):
        await CellxgeneService.reconcile_viewers(factory)
        await CellxgeneService.reconcile_viewers(factory)
    assert viewers.released == []


@pytest.mark.asyncio
async def test_an_unpublish_in_progress_still_completes(session, admin_user, db_engine):
    file_id, _pub_id, rec_id, store = await _published(
        session, admin_user, record_state="releasing", status="unpublishing"
    )
    viewers = _Viewers()
    await _delete(session, admin_user, file_id, store, viewers)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(svc, "get_cellxgene_adapter", return_value=viewers):
        await CellxgeneService.reconcile_viewers(factory)
    rec = await session.get(CellxgeneViewerWorkload, rec_id, populate_existing=True)
    assert rec.state == "released" and rec.publication_deleted_at is not None


@pytest.mark.asyncio
async def test_a_legacy_publication_without_a_record_gets_one(session, admin_user):
    file_id, pub_id, rec_id, store = await _published(session, admin_user)
    await session.delete(await session.get(CellxgeneViewerWorkload, rec_id))
    await session.commit()
    await _delete(session, admin_user, file_id, store, _Viewers())
    rows = (
        (await session.execute(select(CellxgeneViewerWorkload).where(CellxgeneViewerWorkload.publication_id == pub_id)))
        .scalars()
        .all()
    )
    assert [(r.attempt, r.state) for r in rows] == [("legacy", "retained")]


@pytest.mark.asyncio
async def test_a_later_teardown_covers_the_retained_viewers_service(session, admin_user, db_engine):
    file_id, pub_id, rec_id, store = await _published(session, admin_user)
    viewers = _Viewers()
    await _delete(session, admin_user, file_id, store, viewers)
    viewers.listing = [
        ViewerService(
            name=f"cellxgene-{pub_id}",
            uid="svc",
            service_type="LoadBalancer",
            publication_id=pub_id,
            attempt="a1",
            organization_id=admin_user.organization_id,
            selector={"app": f"cellxgene-{pub_id}"},
            selects_viewer=True,
        )
    ]
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(svc, "get_cellxgene_adapter", return_value=viewers):
        assert await release_viewer_listeners(factory, poll_seconds=0) == 1
    [(workload, service_only)] = viewers.released
    assert service_only and workload.publication_id == pub_id and workload.attempt == "a1"
