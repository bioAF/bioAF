import logging
from dataclasses import dataclass
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.registry import get_cellxgene_adapter
from app.exceptions import NotFoundError, ValidationError
from app.adapters.models import ResourceRelease, ViewerLaunchIncomplete, ViewerRelease, ViewerWorkload
from app.models.cellxgene_publication import CellxgenePublication
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.models.file import File
from app.services.audit_service import log_action
from app import runtime

logger = logging.getLogger("bioaf.cellxgene_service")


# The startup budget the former in-process poll gave a viewer: five minutes to become ready, then up to
# three more for its load balancer address (published without one after that, as before). Persisted
# as deadlines on the workload record, so a restart never resets them.
READINESS_BUDGET = timedelta(minutes=5)
ADDRESS_BUDGET = timedelta(minutes=3)
# A release that keeps failing is retried on every pass; this many attempts then leave it for an operator.
MAX_RELEASE_ATTEMPTS = 50
# After a create whose outcome is unknown (an exception: a lost reply, a timeout), the API server may still apply
# it: the attempt stays under reconciliation this long, so a late object is released by the attempt's labels
# (never created again) before absence closes the attempt.
LATE_CREATE_WINDOW = timedelta(hours=1)
ACTIVE_STATES = ("creating", "observing", "releasing")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def viewer_workload_for(record: CellxgeneViewerWorkload) -> ViewerWorkload:
    """The BAL identity of a recorded attempt (``legacy`` attempts use the verified legacy labels)."""
    return ViewerWorkload(
        publication_id=record.publication_id,
        # Legacy viewers keep their organization (a present organization label must name it) and carry no attempt.
        organization_id=record.organization_id,
        attempt=None if record.attempt == LEGACY_ATTEMPT else record.attempt,
        namespace=record.namespace,
        deployment_name=record.deployment_name,
        service_name=record.service_name,
        deployment_uid=record.deployment_uid,
        service_uid=record.service_uid,
        key_secret_uid=record.key_secret_uid,
        cluster_instance=record.cluster_instance,
        dataset_version=record.dataset_version,
        # Every delete is under the UID recorded for that resource (the one durable ownership decision); discovery
        # (``_discover_identity``) records UIDs first, and the creator discovers its own lost replies.
        strict=True,
    )


# A publication from before attempts were recorded: its resources carry no attempt label.
LEGACY_ATTEMPT = "legacy"


async def _transition(session: AsyncSession, pub_id: int, org_id: int, expected: tuple | None, **values) -> bool:
    """One guarded publication update (organization, expected status, or any when None); True when it applied.

    False also when the row is gone (deleted with its File): never an ORM flush that would raise."""
    from sqlalchemy import true, update

    result = await session.execute(
        update(CellxgenePublication)
        .where(
            CellxgenePublication.id == pub_id,
            CellxgenePublication.organization_id == org_id,
            CellxgenePublication.status.in_(expected) if expected is not None else true(),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


class CellxgeneService:
    @staticmethod
    async def publish_dataset(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        file_id: int,
        experiment_id: int | None,
        dataset_name: str,
    ) -> CellxgenePublication:
        """Publish an h5ad file to cellxgene.

        The File and the optional Experiment are checked against ``org_id`` before any read or work.
        The publication and its workload record (cluster instance, names, attempt, deadlines, dataset
        version) are committed before anything is created; the deployment's UIDs are recorded after.
        Readiness, publication and cleanup are the scheduled ``reconcile_viewers`` pass.
        """
        runtime.require_admission("cellxgene publish")
        result = await session.execute(
            select(File).where(
                File.id == file_id,
                File.organization_id == org_id,
                File.deleted_at.is_(None),
                File.storage_deleted.is_(False),
            )
        )
        file = result.scalar_one_or_none()
        if not file:
            raise NotFoundError("File not found")
        if file.file_type != "h5ad":
            raise ValidationError("Only h5ad files can be published to cellxgene")
        if experiment_id is not None:
            from app.services.entity_references import verify_association_targets

            await verify_association_targets(session, org_id, experiment_id=experiment_id)

        pub = CellxgenePublication(
            organization_id=org_id,
            file_id=file_id,
            experiment_id=experiment_id,
            dataset_name=dataset_name,
            status="publishing",
            published_by_user_id=user_id,
        )
        session.add(pub)
        await session.flush()

        # Generate stable URL
        pub.stable_url = f"/cellxgene/{pub.id}/"

        await log_action(
            session,
            user_id=user_id,
            entity_type="cellxgene_publication",
            entity_id=pub.id,
            action="publish",
            details={"dataset_name": dataset_name, "file_id": file_id},
        )

        adapter = get_cellxgene_adapter()
        now = _now()
        record = CellxgeneViewerWorkload(
            organization_id=org_id,
            publication_id=pub.id,
            attempt=uuid.uuid4().hex[:16],
            cluster_instance=await adapter.workload_cluster_instance(),
            namespace="bioaf-cellxgene",
            deployment_name=f"cellxgene-{pub.id}",
            service_name=f"cellxgene-{pub.id}",
            dataset_version=await _dataset_version(file.storage_uri),
            startup_deadline=now + READINESS_BUDGET,
            address_deadline=now + READINESS_BUDGET + ADDRESS_BUDGET,
            state="creating",
            # Committed before the cluster is touched: a worker that dies during the create leaves its
            # uncertainty on record, so no cleanup or teardown closes the attempt before a late object could land.
            observation={"late_create_until": (now + LATE_CREATE_WINDOW).isoformat()},
        )
        session.add(record)
        if record.cluster_instance is None:
            # Without the verified deployment target, a later observation or release could not tell this
            # viewer's absence from absence on another cluster: nothing is created.
            logger.error("cellxgene publication %d: its cluster could not be verified; not deployed", pub.id)
            pub.status = "failed"
            record.state = "released"
            record.observation = {"refused": "cluster unverified"}
            await session.flush()
            return pub
        if record.dataset_version is None:
            # Without the object's version there is no evidence of which bytes a viewer would serve:
            # nothing is created, and the publication fails through its existing failure path.
            logger.error("cellxgene publication %d: dataset version unavailable; not deployed", pub.id)
            pub.status = "failed"
            record.state = "released"
            record.observation = {"refused": "dataset version unavailable"}
            await session.flush()
            return pub
        # Durable before the cluster is touched: a crash or a lost reply leaves the attempt to reconcile.
        await session.commit()
        attempt = record.attempt

        # Shared hold on the creation gate for the whole create (released when the caller commits): a
        # compute teardown waits for it, and while a teardown has creation closed nothing is created.

        await session.execute(select(func.pg_advisory_xact_lock_shared(_CREATION_LOCK)))
        # The File, share-locked through the create and checked again (File deletion locks it first, then
        # the attempts: the same order here). A File deleted after the first check is never served, even
        # when another File keeps its stored object readable.
        live = await session.scalar(
            select(File.id)
            .where(
                File.id == file_id,
                File.organization_id == org_id,
                File.deleted_at.is_(None),
                File.storage_deleted.is_(False),
            )
            .with_for_update(read=True)
        )
        # The attempt stays locked for the whole create (released when the caller commits): an Unpublish,
        # a File deletion or the reconciler waits for it, so none can settle the attempt while its
        # resources are still being created. Recheck it first: one that already left ``creating``
        # (withdrawn or retained before the create started) is never created. Lock order everywhere:
        # the attempt record, then the publication.
        await session.refresh(record, with_for_update=True)
        if record.attempt != attempt or record.state != "creating":
            return pub
        refused = None
        if live is None:
            refused = "file deleted while publishing"
            logger.warning("cellxgene publication %d not deployed: its File was deleted", pub.id)
        elif await _creation_closed(session):
            refused = "compute teardown in progress"
            logger.warning("cellxgene publication %d not deployed: a compute teardown is in progress", pub.id)
        if refused:
            record.state = "released"
            record.observation = {"refused": refused}
            await _transition(session, pub.id, org_id, ("publishing",), status="failed")
            await session.flush()
            from sqlalchemy.orm.attributes import set_committed_value

            set_committed_value(pub, "status", "failed")
            return pub

        deployed = None
        try:
            deployed = await adapter.deploy(
                pub.id, file.storage_uri, dataset_name, workload=viewer_workload_for(record)
            )
        except ViewerLaunchIncomplete as e:
            # Some of it was created: exactly the identities the API server returned are recorded (the creates that
            # did not answer stay covered by the creation window below).
            logger.error("Cellxgene publication %d was only partly deployed: %s", pub.id, e)
            _record_created(record, e.info)
        except Exception as e:
            logger.error("Failed to deploy cellxgene pod for publication %d: %s", pub.id, e)

        if deployed is not None:
            # Every create returned: nothing of this attempt can still land.
            record.observation = {k: v for k, v in (record.observation or {}).items() if k != "late_create_until"}
            _record_created(record, deployed)
            if record.state == "creating":
                record.state = "observing"
        elif record.state == "creating":
            # Anything a lost reply created is released by the reconciler (verified ownership first), including
            # a create the API server applies later: the attempt stays open through its late-create window.
            await _transition(session, pub.id, org_id, ("publishing",), status="failed")
            record.state = "releasing"
            record.cleanup_cause = "failed_launch"
            record.observation = {
                **(record.observation or {}),
                "late_create_until": (_now() + LATE_CREATE_WINDOW).isoformat(),
            }
        record.updated_at = _now()
        await session.flush()
        from sqlalchemy.orm.attributes import set_committed_value

        current = await session.scalar(select(CellxgenePublication.status).where(CellxgenePublication.id == pub.id))
        if current is None:
            # Deleted with its File while deploying; the record is retained for operators.
            logger.warning("cellxgene publication %d was deleted while it was being deployed", pub.id)
        else:
            set_committed_value(pub, "status", current)
        return pub

    @staticmethod
    async def unpublish_dataset(
        session: AsyncSession, org_id: int, publication_id: int, user_id: int
    ) -> CellxgenePublication | None:
        """Withdraw a publication: record the cleanup first, then release the viewer, verified.

        The publication reads ``unpublished`` once both deletes were accepted (as before) and ``failed``
        when a release could not be attempted or was refused; in both cases the cleanup stays recorded
        until the resources are confirmed gone, and the scheduled pass retries it. A late readiness
        result can never revive the publication.
        """
        from sqlalchemy.orm.attributes import set_committed_value

        pub = await CellxgeneService.get_publication(session, org_id, publication_id)
        if not pub:
            return None
        # The publication-level lock first (``_lock_publications``): a File deletion or teardown deciding on the same
        # publication's legacy record waits for this Unpublish, never the other way round.
        await _lock_publications(session, [pub.id])

        # One lock order everywhere: the attempt records first, then the publication. Nothing in memory
        # is changed before the records are locked, so no autoflush can take the publication's lock first.
        with session.no_autoflush:
            records = await _active_records(session, org_id, publication_id)
            if not records:
                # Every attempt already released (a repeated Unpublish): release again, idempotently,
                # through the newest record rather than adding a duplicate legacy attempt.
                latest = await _latest_record(session, org_id, publication_id)
                if latest is None:
                    # The one concurrency-safe creation (another Unpublish, a File deletion or a teardown may be
                    # creating it now): the winning record, locked.
                    latest = await _legacy_record_for(session, pub.id, org_id, state="releasing")
                records = [latest] if latest is not None else []
        for record in records:
            record.state = "releasing"
            record.cleanup_cause = "unpublish"
            record.updated_at = _now()
        await session.flush()
        if not await _transition(session, pub.id, org_id, None, status="unpublishing"):
            # Deleted with its File meanwhile; its records were kept, and the cleanup recorded here still runs.
            await session.commit()
            return None
        set_committed_value(pub, "status", "unpublishing")
        await session.commit()
        record_ids = [r.id for r in records]

        adapter = get_cellxgene_adapter()
        failed = False
        outcomes: dict[int, ViewerRelease] = {}
        for record in records:
            try:
                outcomes[record.id] = await _release_verified(session, adapter, record)
            except Exception as e:
                logger.error("Failed to teardown cellxgene pod for publication %d: %s", publication_id, e)
                failed = True
        # The records are read again, locked, before the publication (a File deletion may have changed
        # either while the cluster was answering); each outcome is applied to what is stored now.
        fresh = (
            (
                await session.execute(
                    select(CellxgeneViewerWorkload)
                    .where(CellxgeneViewerWorkload.id.in_(record_ids or [-1]))
                    .order_by(CellxgeneViewerWorkload.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        for record in fresh:
            release = outcomes.get(record.id)
            if release is None:
                continue
            _record_release(record, release)
            failed = failed or release.failed or release.blocked or release.unrecorded
        await session.flush()
        if failed:
            values: dict = {"status": "failed"}
        else:
            values = {"status": "unpublished", "unpublished_at": _now()}
        applied = await _transition(session, pub.id, org_id, ("unpublishing",), **values)

        await log_action(
            session,
            user_id=user_id,
            entity_type="cellxgene_publication",
            entity_id=publication_id,
            action="unpublish",
        )
        await session.flush()
        if not applied:
            current = await session.scalar(select(CellxgenePublication.status).where(CellxgenePublication.id == pub.id))
            if current is None:
                logger.warning("cellxgene publication %d was deleted with its File during Unpublish", pub.id)
                await session.commit()  # the release outcome is kept; the caller answers not found
                return None
            set_committed_value(pub, "status", current)
            return pub
        for key, value in values.items():
            set_committed_value(pub, key, value)
        return pub

    @staticmethod
    async def reconcile_viewers(session_factory, *, now: datetime | None = None, limit: int = 50) -> dict:
        """One pass over recorded viewer attempts: observe starting ones, settle cleanups.

        Restart-safe (all state and deadlines are in the record) and idempotent; each attempt has its
        own short transaction. Publication transitions are guarded by organization and expected status.
        """
        now = now or _now()
        counts = {"observed": 0, "released": 0, "errors": 0}
        async with session_factory() as db:
            rows = (
                await db.execute(
                    select(CellxgeneViewerWorkload.id, CellxgeneViewerWorkload.publication_id)
                    .where(CellxgeneViewerWorkload.state.in_(ACTIVE_STATES))
                    .order_by(CellxgeneViewerWorkload.updated_at, CellxgeneViewerWorkload.id)
                    .limit(limit)
                )
            ).all()
        adapter = get_cellxgene_adapter()
        for record_id, publication_id in rows:
            try:
                async with session_factory() as db:
                    # The one lock order: the publication-level lock first (a teardown recording its inventory, an
                    # Unpublish or a File deletion holds it), then the record.
                    await _lock_publications(db, [publication_id])
                    record = await db.get(CellxgeneViewerWorkload, record_id, with_for_update={"skip_locked": True})
                    if record is None or record.state not in ACTIVE_STATES:
                        continue
                    if record.state == "releasing":
                        await _settle_release(db, adapter, record, now)
                        counts["released"] += int(record.state == "released")
                    else:
                        await _observe(db, adapter, record, now)
                        counts["observed"] += 1
                    record.updated_at = now
                    await db.commit()
            except Exception:
                counts["errors"] += 1
                logger.exception("Reconciling cellxgene viewer record %s failed", record_id)
        return counts

    @staticmethod
    async def list_publications(
        session: AsyncSession, org_id: int, experiment_id: int | None = None
    ) -> list[CellxgenePublication]:
        query = (
            select(CellxgenePublication)
            .options(
                selectinload(CellxgenePublication.file).selectinload(File.uploader),
                selectinload(CellxgenePublication.published_by),
            )
            .where(CellxgenePublication.organization_id == org_id)
        )
        if experiment_id:
            query = query.where(CellxgenePublication.experiment_id == experiment_id)
        query = query.order_by(CellxgenePublication.created_at.desc())

        result = await session.execute(query)
        return list(result.scalars().all())

    @staticmethod
    async def get_publication(session: AsyncSession, org_id: int, publication_id: int) -> CellxgenePublication | None:
        result = await session.execute(
            select(CellxgenePublication)
            .options(
                selectinload(CellxgenePublication.file).selectinload(File.uploader),
                selectinload(CellxgenePublication.published_by),
            )
            .where(
                CellxgenePublication.id == publication_id,
                CellxgenePublication.organization_id == org_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def list_publishable_files(session: AsyncSession, org_id: int) -> list[File]:
        """Return h5ad files that have no active cellxgene publication.

        Eagerly loads project, experiment, and sample relationships for
        display in the publish form.
        """
        from app.models.sample import Sample, sample_files

        active_pub_file_ids = (
            select(CellxgenePublication.file_id)
            .where(
                CellxgenePublication.organization_id == org_id,
                CellxgenePublication.status.in_(["publishing", "published", "running"]),
            )
            .correlate(None)
            .scalar_subquery()
        )

        result = await session.execute(
            select(File)
            .options(
                selectinload(File.project),
                selectinload(File.experiment),
            )
            .where(
                File.organization_id == org_id,
                File.file_type == "h5ad",
                # The same live-File criteria publish applies.
                File.deleted_at.is_(None),
                File.storage_deleted.is_(False),
                File.id.notin_(active_pub_file_ids),
            )
            .order_by(File.created_at.desc())
        )
        files = list(result.scalars().all())

        # Load sample names for each file via the join table
        if files:
            file_ids = [f.id for f in files]
            sample_rows = (
                await session.execute(
                    select(sample_files.c.file_id, Sample.external_id)
                    .join(Sample, Sample.id == sample_files.c.sample_id)
                    .where(sample_files.c.file_id.in_(file_ids))
                )
            ).fetchall()
            file_samples: dict[int, list[str]] = {}
            for fid, sid_ext in sample_rows:
                if sid_ext:
                    file_samples.setdefault(fid, []).append(sid_ext)
            for f in files:
                f._sample_names = file_samples.get(f.id, [])  # type: ignore[attr-defined]
        else:
            for f in files:
                f._sample_names = []  # type: ignore[attr-defined]

        return files


async def _dataset_version(uri: str) -> str | None:
    """The dataset object's version at publish time (recorded; compared before publication)."""
    from app.adapters.registry import get_storage_adapter

    try:
        return (await get_storage_adapter().object_identity(uri)).version
    except Exception as exc:
        logger.warning("Dataset version unavailable at publish (error_type=%s)", type(exc).__name__)
        return None


async def _active_records(session: AsyncSession, org_id: int, publication_id: int) -> list:
    """The publication's unreleased attempts, locked (the same order publish, deletion and reconciliation use)."""
    rows = await session.execute(
        select(CellxgeneViewerWorkload)
        .where(
            CellxgeneViewerWorkload.organization_id == org_id,
            CellxgeneViewerWorkload.publication_id == publication_id,
            CellxgeneViewerWorkload.state.not_in(("released",)),
        )
        .order_by(CellxgeneViewerWorkload.id)
        .with_for_update()
    )
    return list(rows.scalars().all())


async def _latest_record(session: AsyncSession, org_id: int, publication_id: int):
    return (
        await session.execute(
            select(CellxgeneViewerWorkload)
            .where(
                CellxgeneViewerWorkload.organization_id == org_id,
                CellxgeneViewerWorkload.publication_id == publication_id,
            )
            .order_by(CellxgeneViewerWorkload.id.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()


# The publication-level lock (``pg_advisory_xact_lock(namespace, publication id)``): every operation that may create
# a legacy viewer record (Unpublish, File deletion, a compute teardown) takes it first, before it locks or reads any
# viewer record or publication row to decide, so a legacy record's creation is serialized per publication and every
# lock after it follows the one order (attempt records, then publications).
_PUBLICATION_LOCK_NAMESPACE = 0x63786770  # "cxgp"


async def _lock_publications(db: AsyncSession, publication_ids) -> None:
    """Take the publication-level lock for each of ``publication_ids`` (ascending, so callers never cross)."""
    for publication_id in sorted(set(publication_ids)):
        await db.execute(select(func.pg_advisory_xact_lock(_PUBLICATION_LOCK_NAMESPACE, publication_id)))


async def _legacy_record_for(
    db: AsyncSession, publication_id: int, organization_id: int, *, state: str, observation: dict | None = None
) -> CellxgeneViewerWorkload | None:
    """The one creation of a legacy viewer's record (a publication from before attempts were recorded), for
    Unpublish, File deletion and a compute teardown alike: one idempotent insert that yields to a concurrent one
    (waiting for it to commit), then the winning record, read again under its row lock. ``state`` and
    ``observation`` apply only when this call created it; the caller revalidates the winner as stored. None when
    the winner names another organization (it is not provably this publication's)."""
    from sqlalchemy.dialects.postgresql import insert

    await db.flush()
    await db.execute(
        insert(CellxgeneViewerWorkload)
        .values(
            organization_id=organization_id,
            publication_id=publication_id,
            attempt=LEGACY_ATTEMPT,
            namespace="bioaf-cellxgene",
            deployment_name=f"cellxgene-{publication_id}",
            service_name=f"cellxgene-{publication_id}",
            state=state,
            observation=observation,
        )
        .on_conflict_do_nothing(constraint="uq_cellxgene_viewer_workloads_attempt")
    )
    record = (
        await db.execute(
            select(CellxgeneViewerWorkload)
            .where(
                CellxgeneViewerWorkload.publication_id == publication_id,
                CellxgeneViewerWorkload.attempt == LEGACY_ATTEMPT,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if record.organization_id != organization_id:
        logger.warning("The legacy viewer record of publication %s names another organization", publication_id)
        return None
    return record


# Each viewer resource and the column its recorded UID lives in (the Pods are the Deployment's).
UID_COLUMNS = ("deployment_uid", "service_uid", "key_secret_uid")
_RELEASE_UID = {
    "deployment": "deployment_uid",
    "pods": "deployment_uid",
    "service": "service_uid",
    "key_secret": "key_secret_uid",
}


def _record_created(record: CellxgeneViewerWorkload, created) -> None:
    """Record what a create returned (a complete deploy, or ``ViewerLaunchIncomplete``'s partial result), under the
    caller's lock on ``record``: each identity only where none is recorded, so an identity recorded first stands."""
    for column in ("cluster_instance", *UID_COLUMNS):
        value = getattr(created, column, None)
        if value and getattr(record, column) is None:
            setattr(record, column, value)


def _late_create_open(record: CellxgeneViewerWorkload, now: datetime) -> bool:
    until = (record.observation or {}).get("late_create_until")
    if not until:
        return False
    try:
        return now < datetime.fromisoformat(until)
    except ValueError:
        return True  # unreadable: kept open (released only once it is certainly past)


def _discoverable(record: CellxgeneViewerWorkload, now: datetime) -> set[str]:
    """The identity columns of ``record`` that may still be identified from what the cluster holds (by the viewer's
    labels), at ``now``: never a recorded one, never one whose observation was rejected (``identity_conflicts``).
    An attempt: only while a create of it may still land (its creation window). A legacy viewer: everything until it
    is bound to its cluster; after that, only what its binding could not read (``discovery_pending``). Outside that,
    nothing new is ever adopted: an object without a recorded UID is never this viewer's to delete."""
    if record.state == "released":
        return set()
    observation = record.observation or {}
    missing = {c for c in UID_COLUMNS if getattr(record, c) is None} - set(observation.get("identity_conflicts") or ())
    if record.attempt == LEGACY_ATTEMPT:
        if not record.cluster_instance:
            return missing
        return missing & set(observation.get("discovery_pending") or ())
    return missing if _late_create_open(record, now) else set()


def _record_release(record: CellxgeneViewerWorkload, release: ViewerRelease, now: datetime | None = None) -> None:
    """The one interpretation of a viewer release, each resource's obligation on its own. A resource is owed while
    it can still be released (a failed read or delete, a deletion not yet confirmed: retried) or while it may still
    be identified (absent, or present without a recorded UID, while its column is ``_discoverable``: a late create,
    or one discovery could not read). The record is released only when everything is gone and nothing is owed;
    retained for an operator only once nothing is owed and permanent conflicts remain (a namesake, a replacement, an
    object never identified as its own, a replaced cluster), so a conflict on one resource never ends another's
    recovery; a release that keeps failing is retained after ``MAX_RELEASE_ATTEMPTS``."""
    now = now or _now()
    record.observation = {**(record.observation or {}), "release": release.summary()}
    discoverable = _discoverable(record, now)
    retry = [name for name in _RELEASE_UID if getattr(release, name).state in ("failed", "terminating")]
    waiting = [
        name
        for name, column in _RELEASE_UID.items()
        if getattr(release, name).state in ("absent", "unrecorded") and column in discoverable
    ]
    if release.complete and not waiting:
        record.attempts = (record.attempts or 0) + 1
        record.state = "released"
        record.released_at = _now()
    elif retry or (waiting and record.attempt == LEGACY_ATTEMPT):
        # Something of it is still owed: retried (a conflict on another resource never abandons it). An attempt's
        # wait for a late create is bounded by its window instead.
        record.attempts = (record.attempts or 0) + 1
        if record.attempts >= MAX_RELEASE_ATTEMPTS:
            record.state = "retained"
    elif waiting:
        return  # inside the creation window: identified and released once it lands
    else:
        # Nothing owed, only permanent conflicts remain: never deleted automatically.
        record.attempts = (record.attempts or 0) + 1
        record.state = "retained"


@dataclass(frozen=True)
class ViewerIdentity:
    """The outcome of establishing a viewer's identity before a release.

    ``verified``: release under ``workload`` (each resource only under its recorded UID). ``uncertain``: nothing
    could be read or confirmed now (an unreadable cluster, inventory or object): nothing is deleted and the release
    is retried. ``refused``: what is there is not provably this viewer's (nothing vouching for a legacy viewer,
    another cluster): nothing is deleted and the record is left for an operator."""

    kind: str
    workload: ViewerWorkload | None = None
    detail: str = ""


_IDENTITY_COLUMNS = ("cluster_instance", "deployment_uid", "service_uid", "key_secret_uid")


async def _lock(db: AsyncSession, record: CellxgeneViewerWorkload) -> None:
    """Re-read ``record`` under its row lock (held until the caller's transaction ends): what is stored now."""
    await db.refresh(record, with_for_update=True)


async def _legacy_refusal(db: AsyncSession, publication_id: int, organization_id: int | None) -> str | None:
    """Why a viewer from before attempts were recorded is not provably its publication's (None: it is): the one
    legacy evidence rule, for Unpublish, the scheduled pass and a compute teardown alike."""
    if await db.scalar(
        select(CellxgeneViewerWorkload.id)
        .where(
            CellxgeneViewerWorkload.publication_id == publication_id,
            CellxgeneViewerWorkload.attempt != LEGACY_ATTEMPT,
        )
        .limit(1)
    ):
        return "its publication has a recorded attempt, but the object carries no attempt label"
    org = await _legacy_vouching_organization(db, publication_id)
    if org is None:
        return "no publication or record vouches for it"
    if organization_id is not None and organization_id != org:
        return "its organization disagrees with its publication"
    return None


async def _legacy_vouching_organization(db: AsyncSession, publication_id: int) -> int | None:
    """The organization that vouches for a legacy viewer: its publication's, or a retained legacy record's."""
    org = await db.scalar(select(CellxgenePublication.organization_id).where(CellxgenePublication.id == publication_id))
    if org is None:
        org = await db.scalar(
            select(CellxgeneViewerWorkload.organization_id).where(
                CellxgeneViewerWorkload.publication_id == publication_id,
                CellxgeneViewerWorkload.attempt == LEGACY_ATTEMPT,
            )
        )
    return org


async def _discover_identity(
    db: AsyncSession,
    adapter,
    record: CellxgeneViewerWorkload,
    *,
    cluster: str | None = None,
    expect: dict[str, str | None] | None = None,
) -> ViewerIdentity:
    """The one identity decision, for Unpublish, the scheduled pass and a compute teardown alike: for a record with
    something still ``_discoverable``, read each resource once through the provider (``read_viewer_identity``, each
    under its own rule), then decide under the record's row lock on the clock as it is then: the read must still
    describe the record's state (a legacy viewer still unbound, or bound to the same cluster; an attempt on the same
    cluster), and each found UID is recorded only for a column still ``_discoverable`` now (a stale worker, or a
    window that closed while the cluster was read, records nothing). Committed, then the record is locked again and
    returned as stored: the caller revalidates its own state and acts only under that winning identity (a record
    with nothing to discover is re-read as committed, without taking its lock).

    ``expect``: identities the caller has already observed (a teardown's inventory: the Service it listed). The
    observation is committed first (``observed_uids``, the first one per column standing) and constrains every later
    discovery of that column, whoever runs it: only the observed UID can ever be recorded for it. A read that
    disagrees is rejected and never establishes authority: a different object carrying the identity is recorded as a
    conflict on that column (never discovered again, left for an operator). For the caller that made the
    observation, an object no longer there, or no longer readable, records nothing (retried); for a later caller the
    unmet column simply records nothing while the rest of the viewer is decided.

    Each resource on its own: one that could not be read is not recorded and stays owed (an attempt's creation
    window is not closed while any read was unknown; a legacy viewer keeps it ``discovery_pending``); the others are
    recorded. A legacy viewer is bound (its cluster) on positive evidence (its Deployment or Service found) with
    ``_legacy_refusal`` finding nothing. ``cluster``: the cluster a legacy viewer is sought on (a teardown's target),
    else the adapter's current one."""
    if not _discoverable(record, _now()):
        await db.refresh(record)  # nothing to discover: the stored identity, as committed now, governs
        return ViewerIdentity("verified")
    # The publication-level lock before anything is read or decided (re-entrant for a caller that already holds it):
    # a teardown recording its inventory holds it, so no discovery runs between its listing and its record.
    await _lock_publications(db, [record.publication_id])
    if expect:
        await _remember_observed(db, record, expect)
    legacy_unbound = record.attempt == LEGACY_ATTEMPT and not record.cluster_instance
    if legacy_unbound:
        cluster = cluster or await adapter.workload_cluster_instance()
    else:
        cluster = record.cluster_instance
    if not cluster:
        return ViewerIdentity("uncertain", detail="the cluster cannot be confirmed")
    candidate = viewer_workload_for(record).model_copy(update={"cluster_instance": cluster, "strict": False})
    try:
        read = await adapter.read_viewer_identity(candidate)
        why_not = None if read.cluster_instance == cluster else "the read describes another cluster"
    except Exception as exc:
        why_not = f"its objects could not be read ({type(exc).__name__})"
    if why_not:
        if legacy_unbound or expect:
            return ViewerIdentity("uncertain", detail=why_not)
        # Nothing new is identified now; what is recorded still governs (each resource on its own: the undiscovered
        # ones stay owed while ``_discoverable``), so a failed read never holds back a recorded resource's release.
        await db.refresh(record)
        return ViewerIdentity("verified")

    await _lock(db, record)
    now = _now()  # the decision's own clock: a window that closed during the read admits nothing
    superseded = (
        (record.attempt != LEGACY_ATTEMPT or record.cluster_instance is not None)
        if legacy_unbound
        else record.cluster_instance != cluster
    )
    eligible = set() if superseded else _discoverable(record, now)
    if not eligible:
        # Superseded while the cluster was read: nothing new is adopted; the stored identity governs.
        return ViewerIdentity("verified")
    objects = {"deployment_uid": read.deployment, "service_uid": read.service, "key_secret_uid": read.key_secret}
    for column, uid in _observed(record).items():
        if column not in eligible:
            continue
        seen = objects[column]
        if seen.state == "owned" and seen.uid != uid:
            conflicts = sorted({*((record.observation or {}).get("identity_conflicts") or ()), column})
            record.observation = {**(record.observation or {}), "identity_conflicts": conflicts}
            record.updated_at = now
            await db.commit()
            await _lock(db, record)
            return ViewerIdentity("uncertain", detail="another object took its name after it was listed")
        if column in (expect or {}) and (seen.state != "owned" or seen.uid is None):
            return ViewerIdentity("uncertain", detail="it is no longer what was listed")
    unknown = {c for c, o in objects.items() if o.state == "unknown"}
    found = {c: o.uid for c, o in objects.items() if o.state == "owned" and o.uid and c in eligible}
    resolved = {c for c, o in objects.items() if o.state in ("owned", "absent", "foreign")}
    observation = dict(record.observation or {})
    if record.attempt == LEGACY_ATTEMPT:
        if legacy_unbound:
            why = await _legacy_refusal(db, record.publication_id, record.organization_id)
            if why:
                await db.commit()
                return ViewerIdentity("refused", detail=why)
            if not (found.get("deployment_uid") or found.get("service_uid")):
                await db.commit()
                if unknown & {"deployment_uid", "service_uid"}:
                    return ViewerIdentity("uncertain", detail="its Deployment or Service could not be read")
                return ViewerIdentity("refused", detail="nothing of it was found on the current cluster")
            record.cluster_instance = cluster
            pending = eligible & unknown
        else:
            pending = set(observation.get("discovery_pending") or ()) - resolved
        observation["discovery_pending"] = sorted(pending)
        record.observation = observation
    for column, value in found.items():
        setattr(record, column, value)
    if record.attempt != LEGACY_ATTEMPT and record.deployment_uid and record.service_uid and not unknown:
        _close_creation_window(record)
    record.updated_at = now
    await db.commit()
    await _lock(db, record)
    return ViewerIdentity("verified")


def _observed(record: CellxgeneViewerWorkload) -> dict[str, str]:
    """The UIDs an inventory observed for ``record``'s still unrecorded, unconflicted columns (``observed_uids``):
    the only identity discovery may ever record for each."""
    observation = record.observation or {}
    conflicts = set(observation.get("identity_conflicts") or ())
    return {
        column: uid
        for column, uid in (observation.get("observed_uids") or {}).items()
        if column in UID_COLUMNS and uid and getattr(record, column) is None and column not in conflicts
    }


async def _remember_observed(
    db: AsyncSession, record: CellxgeneViewerWorkload, expect: dict[str, str | None], *, commit: bool = True
) -> None:
    """Commit a caller's observation (``expect``) as a constraint on ``record``'s discovery, under its row lock and
    before anything is read, so an inconclusive verification still leaves it: per column not yet recorded, the first
    observation stands (a later, different one is then a conflict, never a replacement)."""
    await _lock(db, record)
    observation = dict(record.observation or {})
    observed = dict(observation.get("observed_uids") or {})
    added = {
        column: uid
        for column, uid in expect.items()
        if uid and column in UID_COLUMNS and getattr(record, column) is None and not observed.get(column)
    }
    if added:
        record.observation = {**observation, "observed_uids": {**observed, **added}}
        record.updated_at = _now()
    if not commit:
        await db.flush()  # committed with the caller's whole inventory
        return
    await db.commit()
    await _lock(db, record)


async def _verified_identity(db: AsyncSession, adapter, record: CellxgeneViewerWorkload) -> ViewerIdentity:
    """The identity a release acts under (Unpublish and the scheduled pass alike): discovery for an eligible
    record, then the recorded identity, as stored under the record's lock, strict (each resource only under its
    recorded UID)."""
    discovered = await _discover_identity(db, adapter, record)
    if discovered.kind != "verified":
        return discovered
    if not record.cluster_instance:
        return ViewerIdentity("refused", detail="no cluster is recorded for it")
    return ViewerIdentity("verified", workload=viewer_workload_for(record))


def _close_creation_window(record: CellxgeneViewerWorkload) -> None:
    """Every create of the attempt is proved to have landed (both objects recorded): nothing can still appear."""
    if (record.observation or {}).get("late_create_until"):
        record.observation = {k: v for k, v in record.observation.items() if k != "late_create_until"}


async def _release_verified(
    db: AsyncSession, adapter, record: CellxgeneViewerWorkload, *, expect: tuple[str, ...] | None = None
) -> ViewerRelease | None:
    """Release ``record``'s viewer under its verified identity, each resource on its own (a foreign object is kept
    while the viewer's own are released); an uncertain identity reads as not released yet (retried), a refused one
    as blocked (left for an operator). Nothing is deleted without its recorded UID. ``expect``: the states the
    caller decided from; when the record, revalidated after discovery, is no longer in one, nothing is released
    (None)."""
    identity = await _verified_identity(db, adapter, record)
    if expect is not None and record.state not in expect:
        return None
    if identity.kind == "verified" and identity.workload is not None:
        return await adapter.release_viewer(identity.workload)
    logger.warning(
        "cellxgene publication %s: not released now (%s: %s)", record.publication_id, identity.kind, identity.detail
    )
    state = "failed" if identity.kind == "uncertain" else "blocked"
    held = ResourceRelease(state=state, detail=identity.detail)
    return ViewerRelease(deployment=held, service=held, pods=held)


async def _settle_release(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    release = await _release_verified(db, adapter, record, expect=("releasing",))
    if release is None:
        return  # settled or retained by another worker while its identity was recorded
    _record_release(record, release, now)
    if record.state == "released" and record.cleanup_cause == "unpublish":
        # Only an Unpublish still in progress becomes ``unpublished``; one that already read ``failed`` keeps that
        # public status (as before), and its completed cleanup is recorded on the viewer record only.
        await _transition(
            db,
            record.publication_id,
            record.organization_id,
            ("unpublishing",),
            status="unpublished",
            unpublished_at=now,
        )


async def _fail_launch(db: AsyncSession, record: CellxgeneViewerWorkload, cause: str) -> None:
    """A failed launch's cleanup, established only through its guarded transition (``publishing`` -> ``failed``).
    When that does not apply, the publication's current state decides, never the stale observation: one already
    failed is cleaned up for this cause; an Unpublish is an explicit cleanup request; a publication deleted with its
    File is retained for operators; anything else (published by another worker) is left as it is."""
    if await _transition(db, record.publication_id, record.organization_id, ("publishing",), status="failed"):
        record.state, record.cleanup_cause = "releasing", cause
        return
    pub = await db.get(CellxgenePublication, record.publication_id, populate_existing=True)
    if pub is None or pub.organization_id != record.organization_id:
        record.state = "retained"
    elif pub.status == "failed":
        record.state, record.cleanup_cause = "releasing", cause
    elif pub.status in ("unpublishing", "unpublished"):
        record.state, record.cleanup_cause = "releasing", "unpublish"


async def _observe(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    # A lost create reply or a worker that died: what exists is identified and recorded first (the one discovery),
    # then observed under the recorded identity. Recording commits, so the record is revalidated (locked again)
    # first: one another worker retained, released or moved on meanwhile (a File deletion) is left as it is.
    observed_state = record.state
    await _discover_identity(db, adapter, record)
    if record.state != observed_state or record.state not in ("creating", "observing"):
        return
    observation = await adapter.observe_viewer(viewer_workload_for(record))
    window = (record.observation or {}).get("late_create_until")
    record.observation = observation.model_dump(exclude_none=True)
    if window:
        record.observation["late_create_until"] = window  # an unresolved create stays on record
    if (
        observation.phase in ("starting", "absent", "creating")
        and record.state == "creating"
        and observation.deployment_uid
    ):
        record.state = "observing"

    if observation.phase == "ready":
        if not observation.address and now < (record.address_deadline or now):
            return  # ready; give the load balancer its remaining budget, as before
        current = await _current_dataset_version(db, record)
        if current is None:
            # No evidence of the File's object right now: not published yet; the deadline still bounds it.
            if record.startup_deadline is None or now < record.startup_deadline + ADDRESS_BUDGET:
                return
            await _fail_launch(db, record, "failed_launch")
            return
        if current != record.dataset_version:
            # The viewer staged whatever the object held when it started; if the File's object was
            # replaced since publish, those may not be the selected bytes. Fail and release.
            logger.error("cellxgene publication %s: its dataset changed while publishing", record.publication_id)
            await _fail_launch(db, record, "dataset_replaced")
            return
        record.accessible = observation.address is not None
        url = f"http://{observation.address}:5005" if observation.address else None
        applied = await _transition(
            db,
            record.publication_id,
            record.organization_id,
            ("publishing",),
            status="published",
            published_at=now,
            access_url=url,
        )
        if applied:
            record.state = "serving"
            return
        # Not publishing any more. A late readiness result never revives it, and a failed transition alone
        # never grants authority to delete: only an explicit cleanup request (Unpublish, a failed launch)
        # releases a viewer. A publication already published by another worker is serving; one deleted
        # with its File is retained for operators.
        pub = await db.get(CellxgenePublication, record.publication_id)
        if pub is None or pub.organization_id != record.organization_id:
            record.state = "retained"
        elif pub.status in ("published", "running"):
            record.state = "serving"
        elif pub.status in ("unpublishing", "unpublished"):
            # An Unpublish is an explicit cleanup request for every attempt of the publication.
            record.state = "releasing"
            record.cleanup_cause = "unpublish"
        return

    if observation.phase == "unknown":
        # A read that could not finish is not a failure; the persisted deadline still bounds it.
        if record.startup_deadline and now < record.startup_deadline + ADDRESS_BUDGET:
            return
    if record.startup_deadline is None or now >= record.startup_deadline:
        logger.error(
            "cellxgene publication %s not ready by its deadline (failure=%s)",
            record.publication_id,
            observation.failure,
        )
        await _fail_launch(db, record, "failed_launch")


async def _current_dataset_version(db: AsyncSession, record: CellxgeneViewerWorkload) -> str | None:
    """The publication's File object version now, or None when it cannot be confirmed."""
    pub = await db.get(CellxgenePublication, record.publication_id)
    if pub is None:
        return None
    file = await db.get(File, pub.file_id)
    if file is None or not file.storage_uri or file.deleted_at is not None or file.storage_deleted:
        return None
    return await _dataset_version(file.storage_uri)


class ViewerListenerCleanupIncomplete(RuntimeError):
    """A compute teardown could not confirm that every viewer load balancer Service is gone.

    Raised before Terraform starts, so nothing is destroyed; the teardown fails through its existing
    path and can be retried. The message names Services, never credentials or addresses.
    """


# How long a teardown waits for the cloud controller to remove each load balancer and its Service.
TEARDOWN_LISTENER_DEADLINE_SECONDS = 600
TEARDOWN_POLL_SECONDS = 10


# Viewer creation gate: publish takes this advisory lock shared around its create; a compute teardown
# takes it exclusively to close creation (``CREATION_CLOSED_KEY``), so no create is in flight past the
# teardown's final inventory and none can start until the teardown has finished.
_CREATION_LOCK = 0x62696F6166637867  # "bioafcxg"
CREATION_CLOSED_KEY = "cellxgene_viewer_creation_closed"


async def _creation_closed(session: AsyncSession) -> bool:
    from app.platform.platform_config_service import PlatformConfigService

    return (await PlatformConfigService.get(session, CREATION_CLOSED_KEY) or "") == "true"


async def close_viewer_creation(session_factory) -> None:
    """Wait for every in-flight viewer create to finish, then refuse new ones (compute teardown)."""

    from app.platform.platform_config_service import PlatformConfigService

    async with session_factory() as db:
        await db.execute(select(func.pg_advisory_xact_lock(_CREATION_LOCK)))
        await PlatformConfigService.set(db, CREATION_CLOSED_KEY, "true")
        await db.commit()


async def reopen_viewer_creation(session_factory=None) -> None:
    """After the teardown ends (destroyed, failed or interrupted): publishing may create viewers again."""
    from app import database
    from app.platform.platform_config_service import PlatformConfigService

    async with (session_factory or database.async_session_factory)() as db:
        await PlatformConfigService.set(db, CREATION_CLOSED_KEY, "false")
        await db.commit()


async def release_viewer_listeners(
    session_factory=None,
    *,
    deadline_seconds: float = TEARDOWN_LISTENER_DEADLINE_SECONDS,
    poll_seconds: float = TEARDOWN_POLL_SECONDS,
    target_instance: str | None = None,
) -> int:
    """Before a compute teardown destroys EKS: remove the viewers' LoadBalancer Services and wait until
    the API server confirms each is gone (its controller has released the load balancer and security
    group). Deployments, publication status and the user's workflow are untouched: an accepted teardown
    already terminates every workload.

    Viewer creation is closed first (``close_viewer_creation``: in-flight creates finish, new ones are
    refused) and reopened by the teardown's end hook, so the final, empty inventory is final. Each
    Service must be bioAF's: a recorded attempt's Service must be on the recorded cluster instance with the
    recorded UID; a Service from before attempts were recorded needs independent evidence (its
    publication or a retained record, in its organization). Deletes carry the live UID and resource
    version. Anything unverifiable, or still present at the deadline, raises
    ``ViewerListenerCleanupIncomplete`` and nothing is destroyed. Returns how many were released.

    ``target_instance`` is the cluster the checked destroy plan deletes: every inventory is listed through a
    client verified for it and must say so (an empty list from another cluster proves nothing), and every
    release is bound to it. Without one, the adapter's current instance is the target.
    """
    import asyncio
    import time

    from app import database

    factory = session_factory or database.async_session_factory
    adapter = get_cellxgene_adapter()
    await close_viewer_creation(factory)
    current_instance = target_instance or await adapter.workload_cluster_instance()
    if not current_instance:
        raise ViewerListenerCleanupIncomplete(
            "The cluster to be destroyed cannot be confirmed, so its viewer load balancers were not touched and "
            "nothing was destroyed. See docs/operations/cellxgene-viewers.md."
        )
    async with factory() as db:
        unresolved = [
            r.publication_id
            for r in (
                await db.execute(
                    select(CellxgeneViewerWorkload).where(
                        CellxgeneViewerWorkload.state != "released",
                        CellxgeneViewerWorkload.cluster_instance.is_distinct_from(None),
                        CellxgeneViewerWorkload.cluster_instance == current_instance,
                    )
                )
            )
            .scalars()
            .all()
            if _late_create_open(r, _now())
        ]
    if unresolved:
        # A create whose outcome is unknown may still produce a load balancer after the final inventory.
        raise ViewerListenerCleanupIncomplete(
            "A viewer of the cluster to be destroyed is still being created (its outcome is unknown), so its "
            f"load balancer may still appear; nothing was destroyed (publications {sorted(set(unresolved))}). "
            "Retry the teardown later; see docs/operations/cellxgene-viewers.md."
        )
    deadline = time.monotonic() + deadline_seconds
    released: set[str] = set()
    while True:
        try:
            inventory = await adapter.list_viewer_services(expected_instance=current_instance)
        except Exception as exc:
            raise ViewerListenerCleanupIncomplete(
                "The viewer Services of the cluster to be destroyed could not be listed on that cluster "
                f"({type(exc).__name__}), so nothing was destroyed. See docs/operations/cellxgene-viewers.md."
            ) from exc
        if inventory.cluster_instance != current_instance:
            raise ViewerListenerCleanupIncomplete(
                "The viewer Service inventory describes another cluster than the one to be destroyed, so nothing "
                "was destroyed. See docs/operations/cellxgene-viewers.md."
            )
        services = [s for s in inventory.services if s.service_type == "LoadBalancer"]
        if not services:
            return len(released)
        # The whole applicable inventory is recorded first, in one transaction under the publication-level lock of
        # every listed viewer (``_lock_publications``, which every discovery takes first): listed again under those
        # locks, and each Service's UID committed as its record's observation (``_remember_observed``) before any of
        # it is verified or deleted. No Unpublish or scheduled pass can discover between the listing and the record,
        # and a verification that stops this pass early never leaves a later entry unobserved.
        services = await _record_inventory(factory, adapter, services, current_instance)
        if not services:
            return len(released)
        for found in services:
            async with factory() as db:
                record, workload, why = await _teardown_identity(db, adapter, found, current_instance)
                if workload is None:
                    raise ViewerListenerCleanupIncomplete(
                        f"The load balancer Service {found.name} in the viewer namespace could not be verified as "
                        f"bioAF's ({why}), so the cluster was not destroyed. See docs/operations/cellxgene-viewers.md."
                    )
                outcome = await adapter.release_viewer(workload, service_only=True)
                if outcome.service.state in ("blocked", "unrecorded"):
                    raise ViewerListenerCleanupIncomplete(
                        f"The load balancer Service {found.name} does not carry its viewer's identity, so the "
                        "cluster was not destroyed. See docs/operations/cellxgene-viewers.md."
                    )
                if record is not None:
                    record.observation = {
                        **(record.observation or {}),
                        "teardown": {"service": outcome.service.state, "at": _now().isoformat()},
                    }
                    record.updated_at = _now()
                    await db.commit()
                if outcome.service.state == "absent":
                    released.add(found.name)
        if time.monotonic() >= deadline:
            names = ", ".join(sorted(s.name for s in services))
            raise ViewerListenerCleanupIncomplete(
                f"These viewer load balancer Services were not confirmed removed in time, so the cluster was not "
                f"destroyed: {names}. Retry the teardown; see docs/operations/cellxgene-viewers.md."
            )
        await asyncio.sleep(poll_seconds)


async def _record_inventory(factory, adapter, listed, current_instance: str):
    """The teardown's inventory, listed again under the publication-level locks of every viewer ``listed`` names and
    recorded as observations in the same transaction (the LoadBalancer Services returned, to verify next)."""
    async with factory() as db:
        await _lock_publications(db, [found.publication_id for found in listed if found.publication_id is not None])
        inventory = await adapter.list_viewer_services(expected_instance=current_instance)
        if inventory.cluster_instance != current_instance:
            raise ViewerListenerCleanupIncomplete(
                "The viewer Service inventory describes another cluster than the one to be destroyed, so nothing "
                "was destroyed. See docs/operations/cellxgene-viewers.md."
            )
        services = [s for s in inventory.services if s.service_type == "LoadBalancer"]
        await _lock_publications(db, [found.publication_id for found in services if found.publication_id is not None])
        # Both listings are observations: the first one recorded per column stands, so a Service that vanished or was
        # replaced between them is still the only identity later discovery may record.
        for found in [*listed, *services]:
            record, _why = await _teardown_record(db, found, current_instance)
            if record is not None and found.uid:
                await _remember_observed(db, record, {"service_uid": found.uid}, commit=False)
        await db.commit()
    return services


async def _teardown_identity(db: AsyncSession, adapter, found, current_instance: str | None):
    """(record, workload, why not): the verified identity a teardown may release ``found`` under. ``found`` is the
    provider's normalized inventory entry (``selects_viewer``: the provider's own Service rule). The identity is the
    one decision every release uses (``_discover_identity``: eligibility and recording, atomic under the record's
    lock), and ``found`` must be exactly the Service recorded on the cluster to be destroyed: a record already bound
    (a legacy viewer is discovered once) never adopts a Service that appeared later."""
    record, why = await _teardown_record(db, found, current_instance)
    if record is None:
        return None, None, why
    # The Service this teardown listed is the observation discovery must agree with: a read of anything else is
    # rejected and never recorded.
    identity = await _discover_identity(
        db, adapter, record, cluster=current_instance, expect={"service_uid": found.uid}
    )
    if identity.kind != "verified":
        return record, None, identity.detail
    # Complete evidence only: the recorded cluster instance and Service UID, both present and both matching.
    if not record.cluster_instance:
        return record, None, "its record has no cluster instance"
    if record.cluster_instance != current_instance:
        return record, None, "its record is on another cluster instance"
    if not record.service_uid:
        return record, None, "its record has no Service UID (it was never identified as this viewer's)"
    if found.uid != record.service_uid:
        return record, None, "its UID is not the recorded one (a replacement)"
    # The recorded identity, unchanged: the adapter rechecks the cluster instance and the UID.
    return record, viewer_workload_for(record), None


async def _teardown_record(db: AsyncSession, found, current_instance: str | None):
    """(record, why not): the record a listed Service belongs to (a recorded attempt's, or a legacy viewer's, created
    once under the publication-level lock when it has none and its publication vouches for it). The first phase of a
    teardown (recording the whole inventory) and its verification share it."""
    if found.publication_id is None or not found.selects_viewer:
        return None, "no publication label, or a selector other than its own viewer"
    if found.name != f"cellxgene-{found.publication_id}":
        return None, "its name is not its viewer's canonical Service name"
    if current_instance is None:
        return None, "the current cluster instance cannot be confirmed"
    if found.attempt is not None:
        record = await _record_for(db, found)
        if record is None:
            return None, "no recorded attempt matches its labels"
    else:
        # From before attempts were recorded: the publication-level lock first (``_lock_publications``), then the one
        # legacy evidence rule (``_legacy_refusal``), then its record (one is created when none exists, so the
        # decision below is made under its lock).
        await _lock_publications(db, [found.publication_id])
        why = await _legacy_refusal(db, found.publication_id, found.organization_id)
        if why:
            return None, why
        organization = await _legacy_vouching_organization(db, found.publication_id)
        record = (
            await _legacy_record_for(
                db,
                found.publication_id,
                organization,
                state="retained",
                observation={"recorded_by": "compute teardown"},
            )
            if organization is not None
            else None
        )
        if record is None:
            return None, "no publication or record in its organization vouches for it"
    return record, None


async def _record_for(db: AsyncSession, found) -> CellxgeneViewerWorkload | None:
    """The recorded attempt a live Service belongs to (publication and attempt labels), if any."""
    if found.attempt is None:
        return None
    return (
        await db.execute(
            select(CellxgeneViewerWorkload).where(
                CellxgeneViewerWorkload.publication_id == found.publication_id,
                CellxgeneViewerWorkload.attempt == found.attempt,
            )
        )
    ).scalar_one_or_none()


async def retain_viewers_of_deleted_file(session: AsyncSession, file_id: int, org_id: int) -> int:
    """Before a File's publication rows are deleted, in the same transaction: keep their viewers' records.

    File deletion never stops a running viewer. Its record (organization, publication, attempt,
    cluster instance, namespace, names and UIDs) stays, marked ``publication_deleted_at``; one that was
    serving or starting becomes ``retained`` (operator inspection only, never cleaned automatically,
    restarts included). An Unpublish or failed-launch cleanup already in progress still completes.
    A publication from before attempts were recorded gets a legacy record so it is not untracked.
    Returns how many records were kept.
    """
    # One lock order everywhere (publish, Unpublish, reconciliation, deletion): attempt records first,
    # then publications, so deleting a File waits for a viewer being created and never deadlocks.
    pub_ids = list(
        (
            await session.execute(
                select(CellxgenePublication.id).where(
                    CellxgenePublication.file_id == file_id, CellxgenePublication.organization_id == org_id
                )
            )
        )
        .scalars()
        .all()
    )
    if pub_ids:
        # The publication-level lock first (``_lock_publications``), as Unpublish and a teardown take it.
        await _lock_publications(session, pub_ids)
        await session.execute(
            select(CellxgeneViewerWorkload.id)
            .where(CellxgeneViewerWorkload.publication_id.in_(pub_ids))
            .order_by(CellxgeneViewerWorkload.id)
            .with_for_update()
        )
        # A publication from before attempts were recorded gets its legacy record now, before any publication row is
        # locked: attempt records first, then publications, for this caller too.
        for pub_id, status in (
            await session.execute(
                select(CellxgenePublication.id, CellxgenePublication.status).where(CellxgenePublication.id.in_(pub_ids))
            )
        ).all():
            has_record = await session.scalar(
                select(CellxgeneViewerWorkload.id)
                .where(
                    CellxgeneViewerWorkload.publication_id == pub_id,
                    CellxgeneViewerWorkload.organization_id == org_id,
                )
                .limit(1)
            )
            if has_record is None and status in ("publishing", "published", "running", "unpublishing", "failed"):
                # The one concurrency-safe creation: the winning record (another operation may have created it).
                await _legacy_record_for(session, pub_id, org_id, state="retained")
    pubs = (
        (
            await session.execute(
                select(CellxgenePublication).where(CellxgenePublication.id.in_(pub_ids or [-1])).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    now = _now()
    kept = 0
    for pub in pubs:
        records = (
            (
                await session.execute(
                    select(CellxgeneViewerWorkload)
                    .where(
                        CellxgeneViewerWorkload.publication_id == pub.id,
                        CellxgeneViewerWorkload.organization_id == org_id,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for record in records:
            record.publication_deleted_at = now
            if record.state in ("creating", "observing", "serving"):
                record.state = "retained"
                record.cleanup_cause = None
            record.updated_at = now
            kept += 1
    await session.flush()
    if kept:
        logger.warning("File %s deleted with %d viewer record(s) kept for operator review", file_id, kept)
    return kept
