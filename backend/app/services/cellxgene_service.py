import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.registry import get_cellxgene_adapter
from app.exceptions import NotFoundError, ValidationError
from app.adapters.models import ViewerRelease, ViewerWorkload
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
ACTIVE_STATES = ("creating", "observing", "releasing")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def viewer_workload_for(record: CellxgeneViewerWorkload) -> ViewerWorkload:
    """The BAL identity of a recorded attempt (``legacy`` attempts use the verified legacy labels)."""
    return ViewerWorkload(
        publication_id=record.publication_id,
        organization_id=record.organization_id if record.attempt != LEGACY_ATTEMPT else None,
        attempt=None if record.attempt == LEGACY_ATTEMPT else record.attempt,
        namespace=record.namespace,
        deployment_name=record.deployment_name,
        service_name=record.service_name,
        deployment_uid=record.deployment_uid,
        service_uid=record.service_uid,
        cluster_instance=record.cluster_instance,
    )


# A publication from before attempts were recorded: its resources carry no attempt label.
LEGACY_ATTEMPT = "legacy"


async def _transition(session: AsyncSession, pub_id: int, org_id: int, expected: tuple, **values) -> bool:
    """One guarded publication update (organization, expected status); True when it applied."""
    from sqlalchemy import update

    result = await session.execute(
        update(CellxgenePublication)
        .where(
            CellxgenePublication.id == pub_id,
            CellxgenePublication.organization_id == org_id,
            CellxgenePublication.status.in_(expected),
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
        instance_of = getattr(adapter, "workload_cluster_instance", None)
        record = CellxgeneViewerWorkload(
            organization_id=org_id,
            publication_id=pub.id,
            attempt=uuid.uuid4().hex[:16],
            cluster_instance=await instance_of() if callable(instance_of) else None,
            namespace="bioaf-cellxgene",
            deployment_name=f"cellxgene-{pub.id}",
            service_name=f"cellxgene-{pub.id}",
            dataset_version=await _dataset_version(file.storage_uri),
            startup_deadline=now + READINESS_BUDGET,
            address_deadline=now + READINESS_BUDGET + ADDRESS_BUDGET,
            state="creating",
        )
        session.add(record)
        # Durable before the cluster is touched: a crash or a lost reply leaves the attempt to reconcile.
        await session.commit()

        try:
            instance = await adapter.deploy(
                pub.id, file.storage_uri, dataset_name, workload=viewer_workload_for(record)
            )
            details = instance.provider_details or {}
            record.deployment_uid = details.get("deployment_uid")
            record.service_uid = details.get("service_uid")
            record.state = "observing"
        except Exception as e:
            logger.error("Failed to deploy cellxgene pod for publication %d: %s", pub.id, e)
            pub.status = "failed"
            # Anything a lost reply created is released by the reconciler (verified ownership first).
            record.state = "releasing"
            record.cleanup_cause = "failed_launch"
        record.updated_at = _now()
        await session.flush()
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
        pub = await CellxgeneService.get_publication(session, org_id, publication_id)
        if not pub:
            return None

        pub.status = "unpublishing"
        records = await _active_records(session, org_id, publication_id)
        if not records:
            records = [_legacy_record(pub)]
            session.add(records[0])
        for record in records:
            record.state = "releasing"
            record.cleanup_cause = "unpublish"
            record.updated_at = _now()
        await session.commit()

        adapter = get_cellxgene_adapter()
        failed = False
        for record in records:
            try:
                release = await adapter.release_viewer(viewer_workload_for(record))
            except Exception as e:
                logger.error("Failed to teardown cellxgene pod for publication %d: %s", publication_id, e)
                failed = True
                continue
            _record_release(record, release)
            failed = failed or release.failed or release.blocked
        if failed:
            pub.status = "failed"
        else:
            pub.status = "unpublished"
            pub.unpublished_at = _now()

        await log_action(
            session,
            user_id=user_id,
            entity_type="cellxgene_publication",
            entity_id=publication_id,
            action="unpublish",
        )
        await session.flush()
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
            ids = (
                (
                    await db.execute(
                        select(CellxgeneViewerWorkload.id)
                        .where(CellxgeneViewerWorkload.state.in_(ACTIVE_STATES))
                        .order_by(CellxgeneViewerWorkload.updated_at, CellxgeneViewerWorkload.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        adapter = get_cellxgene_adapter()
        for record_id in ids:
            try:
                async with session_factory() as db:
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
    rows = await session.execute(
        select(CellxgeneViewerWorkload).where(
            CellxgeneViewerWorkload.organization_id == org_id,
            CellxgeneViewerWorkload.publication_id == publication_id,
            CellxgeneViewerWorkload.state.not_in(("released",)),
        )
    )
    return list(rows.scalars().all())


def _legacy_record(pub: CellxgenePublication) -> CellxgeneViewerWorkload:
    """A record for a publication from before attempts were recorded (verified legacy labels)."""
    return CellxgeneViewerWorkload(
        organization_id=pub.organization_id,
        publication_id=pub.id,
        attempt=LEGACY_ATTEMPT,
        namespace="bioaf-cellxgene",
        deployment_name=f"cellxgene-{pub.id}",
        service_name=f"cellxgene-{pub.id}",
        state="releasing",
    )


def _record_release(record: CellxgeneViewerWorkload, release: ViewerRelease) -> None:
    record.attempts = (record.attempts or 0) + 1
    record.observation = {**(record.observation or {}), "release": release.summary()}
    if release.complete:
        record.state = "released"
        record.released_at = _now()
    elif release.blocked:
        # A namesake or a replaced cluster: never deleted automatically; an operator reviews it.
        record.state = "retained"
    elif record.attempts >= MAX_RELEASE_ATTEMPTS:
        record.state = "retained"


async def _settle_release(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    release = await adapter.release_viewer(viewer_workload_for(record))
    _record_release(record, release)
    if record.state == "released" and record.cleanup_cause == "unpublish":
        await _transition(
            db,
            record.publication_id,
            record.organization_id,
            ("unpublishing",),
            status="unpublished",
            unpublished_at=now,
        )


async def _observe(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    observation = await adapter.observe_viewer(viewer_workload_for(record))
    record.observation = observation.model_dump(exclude_none=True)
    if observation.deployment_uid and not record.deployment_uid:
        record.deployment_uid = observation.deployment_uid  # a lost create reply, reconciled
    if observation.service_uid and not record.service_uid:
        record.service_uid = observation.service_uid
    if (
        observation.phase in ("starting", "absent", "creating")
        and record.state == "creating"
        and observation.deployment_uid
    ):
        record.state = "observing"

    if observation.phase == "ready":
        if not observation.address and now < (record.address_deadline or now):
            return  # ready; give the load balancer its remaining budget, as before
        if record.dataset_version and await _dataset_replaced(db, record):
            # The viewer staged whatever the object held when it started; if the File's object was
            # replaced since publish, those may not be the selected bytes. Fail and release.
            logger.error("cellxgene publication %s: its dataset changed while publishing", record.publication_id)
            await _transition(db, record.publication_id, record.organization_id, ("publishing",), status="failed")
            record.state = "releasing"
            record.cleanup_cause = "dataset_replaced"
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
        record.state = "serving" if applied else "releasing"
        if not applied:
            # Unpublished, failed or deleted meanwhile: a late readiness result never revives it.
            record.cleanup_cause = record.cleanup_cause or "superseded"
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
        await _transition(db, record.publication_id, record.organization_id, ("publishing",), status="failed")
        record.state = "releasing"
        record.cleanup_cause = "failed_launch"


async def _dataset_replaced(db: AsyncSession, record: CellxgeneViewerWorkload) -> bool:
    """Whether the publication's File object no longer has the version recorded at publish."""
    pub = await db.get(CellxgenePublication, record.publication_id)
    if pub is None:
        return False
    file = await db.get(File, pub.file_id)
    if file is None or not file.storage_uri:
        return False
    current = await _dataset_version(file.storage_uri)
    return current is not None and current != record.dataset_version


class ViewerListenerCleanupIncomplete(RuntimeError):
    """A compute teardown could not confirm that every viewer load balancer Service is gone.

    Raised before Terraform starts, so nothing is destroyed; the teardown fails through its existing
    path and can be retried. The message names Services, never credentials or addresses.
    """


# How long a teardown waits for the cloud controller to remove each load balancer and its Service.
TEARDOWN_LISTENER_DEADLINE_SECONDS = 600
TEARDOWN_POLL_SECONDS = 10


async def release_viewer_listeners(
    session_factory=None,
    *,
    deadline_seconds: float = TEARDOWN_LISTENER_DEADLINE_SECONDS,
    poll_seconds: float = TEARDOWN_POLL_SECONDS,
) -> int:
    """Before a compute teardown destroys EKS: remove the viewers' LoadBalancer Services and wait until
    the API server confirms each is gone (its controller has released the load balancer and security
    group). Deployments, publication status and the user's workflow are untouched: an accepted teardown
    already terminates every workload.

    The inventory is the cluster's own listing, re-read until it is empty, so a Service created late is
    found too, including one whose publication row is gone. Each one must carry the managed and
    publication labels and select its own viewer (verified legacy ownership for older ones, attempt
    and organization when labelled); its live UID is the delete precondition. An unverifiable one, or
    one still present at the deadline, raises ``ViewerListenerCleanupIncomplete``. Progress is recorded
    on each attempt's record, in its own transaction. Returns how many Services were released.
    """
    import asyncio
    import time

    from app import database

    factory = session_factory or database.async_session_factory
    adapter = get_cellxgene_adapter()
    deadline = time.monotonic() + deadline_seconds
    released: set[str] = set()
    while True:
        services = [s for s in await adapter.list_viewer_services() if s.service_type == "LoadBalancer"]
        if not services:
            return len(released)
        unverifiable = [
            s.name
            for s in services
            if s.publication_id is None or s.selector != {"app": f"cellxgene-{s.publication_id}"}
        ]
        if unverifiable:
            raise ViewerListenerCleanupIncomplete(
                "These load balancer Services in the viewer namespace could not be verified as bioAF's, so the "
                f"cluster was not destroyed: {', '.join(sorted(unverifiable))}. See docs/operations/cellxgene-viewers.md."
            )
        for found in services:
            async with factory() as db:
                record = await _record_for(db, found)
                workload = (
                    viewer_workload_for(record).model_copy(update={"service_uid": found.uid, "cluster_instance": None})
                    if record is not None
                    else ViewerWorkload(
                        publication_id=found.publication_id,
                        organization_id=found.organization_id,
                        attempt=found.attempt,
                        namespace="bioaf-cellxgene",
                        deployment_name=f"cellxgene-{found.publication_id}",
                        service_name=found.name,
                        service_uid=found.uid,
                    )
                )
                outcome = await adapter.release_viewer(workload, service_only=True)
                if outcome.service.state == "blocked":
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
    pubs = (
        (
            await session.execute(
                select(CellxgenePublication)
                .where(CellxgenePublication.file_id == file_id, CellxgenePublication.organization_id == org_id)
                .with_for_update()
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
        if not records and pub.status in ("publishing", "published", "running", "unpublishing", "failed"):
            legacy = _legacy_record(pub)
            legacy.state = "retained"
            session.add(legacy)
            records = [legacy]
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
