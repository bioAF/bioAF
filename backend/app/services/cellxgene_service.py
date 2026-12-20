import logging
from dataclasses import dataclass
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.registry import get_cellxgene_adapter
from app.exceptions import NotFoundError, ValidationError
from app.adapters.models import ResourceRelease, ViewerRelease, ViewerWorkload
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
        from sqlalchemy import func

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
        except Exception as e:
            logger.error("Failed to deploy cellxgene pod for publication %d: %s", pub.id, e)

        if deployed is not None:
            # Every create returned: nothing of this attempt can still land.
            record.observation = {k: v for k, v in (record.observation or {}).items() if k != "late_create_until"}
            record.deployment_uid = record.deployment_uid or deployed.deployment_uid
            record.service_uid = record.service_uid or deployed.service_uid
            record.key_secret_uid = record.key_secret_uid or deployed.key_secret_uid
            # The instance the create went to, when the publish-time lookup could not tell (a transient
            # failure): without it a later teardown could not verify this viewer's load balancer.
            record.cluster_instance = record.cluster_instance or deployed.cluster_instance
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

        # One lock order everywhere: the attempt records first, then the publication. Nothing in memory
        # is changed before the records are locked, so no autoflush can take the publication's lock first.
        with session.no_autoflush:
            records = await _active_records(session, org_id, publication_id)
            if not records:
                # Every attempt already released (a repeated Unpublish): release again, idempotently,
                # through the newest record rather than adding a duplicate legacy attempt.
                latest = await _latest_record(session, org_id, publication_id)
                if latest is not None:
                    records = [latest]
                else:
                    records = [_legacy_record(pub)]
                    session.add(records[0])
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


def _late_create_open(record: CellxgeneViewerWorkload, now: datetime) -> bool:
    until = (record.observation or {}).get("late_create_until")
    if not until:
        return False
    try:
        return now < datetime.fromisoformat(until)
    except ValueError:
        return True  # unreadable: kept open (released only once it is certainly past)


def _record_release(record: CellxgeneViewerWorkload, release: ViewerRelease, now: datetime | None = None) -> None:
    """The one interpretation of a viewer release: released only when everything is gone and no create whose
    outcome was unknown can still land (``late_create_until``); a namesake or an unverifiable cluster is
    retained for an operator; a release that keeps failing is retained after ``MAX_RELEASE_ATTEMPTS``."""
    now = now or _now()
    record.observation = {**(record.observation or {}), "release": release.summary()}
    if (release.complete or (release.unrecorded and not release.blocked)) and _late_create_open(record, now):
        # Absent so far, or something of it not yet identified: a late create may still land, and is identified and
        # released then (bounded by the window).
        return
    record.attempts = (record.attempts or 0) + 1
    if release.complete:
        record.state = "released"
        record.released_at = _now()
    elif release.blocked or release.unrecorded:
        # A namesake, a replacement, an object under its names never identified as its own, or a replaced
        # cluster: never deleted automatically; an operator reviews it.
        # A namesake or a replaced cluster: never deleted automatically; an operator reviews it.
        record.state = "retained"
    elif record.attempts >= MAX_RELEASE_ATTEMPTS:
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


async def _record_identity(db: AsyncSession, record: CellxgeneViewerWorkload, **found: str | None) -> None:
    """The one durable ownership decision per resource: each found value is recorded only where none is recorded
    at that moment (one conditional statement, ``COALESCE``: concurrent workers never overwrite one another), then
    the record is read again and the winning identity is the one every later delete uses. Committed before
    anything acts on it."""
    from sqlalchemy import func, update

    values = {k: v for k, v in found.items() if v}
    unknown = set(values) - set(_IDENTITY_COLUMNS)
    if unknown:
        raise ValueError(f"not identity columns: {sorted(unknown)}")
    if values:
        await db.execute(
            update(CellxgeneViewerWorkload)
            .where(CellxgeneViewerWorkload.id == record.id)
            .values(
                {
                    **{
                        getattr(CellxgeneViewerWorkload, k): func.coalesce(getattr(CellxgeneViewerWorkload, k), v)
                        for k, v in values.items()
                    },
                    CellxgeneViewerWorkload.updated_at: _now(),
                }
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    await db.refresh(record)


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


def _discovery_open(record: CellxgeneViewerWorkload, now: datetime) -> bool:
    """Whether objects of the viewer may still be identified by their labels: a legacy viewer once, while it is not
    yet bound to its cluster; an attempt only while a create of it may still land (its creation window). Outside
    that, nothing new is ever adopted: an object without a recorded UID is never this viewer's to delete."""
    legacy_unbound = record.attempt == LEGACY_ATTEMPT and not record.cluster_instance
    return legacy_unbound or _late_create_open(record, now)


async def _discover_identity(db: AsyncSession, adapter, record: CellxgeneViewerWorkload) -> ViewerIdentity:
    """Identify and record what of the viewer exists now, for an eligible record (``_discovery_open``), through the
    provider's identity read (each resource under its own rule) and ``_record_identity``. A legacy viewer is bound
    to the current cluster only on positive evidence (one of its objects, and ``_legacy_refusal`` finding nothing).
    When the Deployment and the Service are both recorded every create has landed: the creation window closes."""
    now = _now()
    missing = not (record.deployment_uid and record.service_uid and record.key_secret_uid)
    if not missing or not _discovery_open(record, now):
        return ViewerIdentity("verified")
    legacy_unbound = record.attempt == LEGACY_ATTEMPT and not record.cluster_instance
    cluster = record.cluster_instance or (await adapter.workload_cluster_instance() if legacy_unbound else None)
    if not cluster:
        return ViewerIdentity("uncertain", detail="the cluster cannot be confirmed")
    candidate = viewer_workload_for(record).model_copy(update={"cluster_instance": cluster, "strict": False})
    try:
        read = await adapter.read_viewer_identity(candidate)
    except Exception as exc:
        return ViewerIdentity("uncertain", detail=f"its objects could not be read ({type(exc).__name__})")
    if read.cluster_instance != cluster:
        return ViewerIdentity("uncertain", detail="the read describes another cluster")
    objects = {"deployment_uid": read.deployment, "service_uid": read.service, "key_secret_uid": read.key_secret}
    if any(o.state == "unknown" for o in objects.values()):
        return ViewerIdentity("uncertain", detail="some of its objects could not be read")
    found = {k: o.uid for k, o in objects.items() if o.state == "owned" and o.uid}
    if legacy_unbound:
        why = await _legacy_refusal(db, record.publication_id, record.organization_id)
        if why:
            return ViewerIdentity("refused", detail=why)
        if not (found.get("deployment_uid") or found.get("service_uid")):
            return ViewerIdentity("refused", detail="nothing of it was found on the current cluster")
        found["cluster_instance"] = cluster
    await _record_identity(db, record, **found)
    if record.deployment_uid and record.service_uid:
        _close_creation_window(record)
        await db.commit()
    return ViewerIdentity("verified")


async def _verified_identity(db: AsyncSession, adapter, record: CellxgeneViewerWorkload) -> ViewerIdentity:
    """The identity a release acts under (Unpublish and the scheduled pass alike): discovery for an eligible
    record, then the recorded identity, re-read, strict (each resource only under its recorded UID)."""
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


async def _release_verified(db: AsyncSession, adapter, record: CellxgeneViewerWorkload) -> ViewerRelease:
    """Release ``record``'s viewer under its verified identity, each resource on its own (a foreign object is kept
    while the viewer's own are released); an uncertain identity reads as not released yet (retried), a refused one
    as blocked (left for an operator). Nothing is deleted without its recorded UID."""
    identity = await _verified_identity(db, adapter, record)
    if identity.kind == "verified" and identity.workload is not None:
        return await adapter.release_viewer(identity.workload)
    logger.warning(
        "cellxgene publication %s: not released now (%s: %s)", record.publication_id, identity.kind, identity.detail
    )
    state = "failed" if identity.kind == "uncertain" else "blocked"
    held = ResourceRelease(state=state, detail=identity.detail)
    return ViewerRelease(deployment=held, service=held, pods=held)


async def _settle_release(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    release = await _release_verified(db, adapter, record)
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


async def _observe(db: AsyncSession, adapter, record: CellxgeneViewerWorkload, now: datetime) -> None:
    # A lost create reply or a worker that died: what exists is identified and recorded first (the one discovery),
    # then observed under the recorded identity.
    await _discover_identity(db, adapter, record)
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
            await _transition(db, record.publication_id, record.organization_id, ("publishing",), status="failed")
            record.state = "releasing"
            record.cleanup_cause = "failed_launch"
            return
        if current != record.dataset_version:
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
        await _transition(db, record.publication_id, record.organization_id, ("publishing",), status="failed")
        record.state = "releasing"
        record.cleanup_cause = "failed_launch"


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
    from sqlalchemy import func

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
        for found in services:
            async with factory() as db:
                record, workload, why = await _teardown_identity(db, found, current_instance)
                if workload is None:
                    raise ViewerListenerCleanupIncomplete(
                        f"The load balancer Service {found.name} in the viewer namespace could not be verified as "
                        f"bioAF's ({why}), so the cluster was not destroyed. See docs/operations/cellxgene-viewers.md."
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


async def _teardown_identity(db: AsyncSession, found, current_instance: str | None):
    """(record, workload, why not): the verified identity a teardown may release ``found`` under, recorded through
    ``_record_identity`` (the one durable ownership decision) before anything is deleted. ``found`` is the provider's
    normalized inventory entry (``selects_viewer``: the provider's own Service rule)."""
    if found.publication_id is None or not found.selects_viewer:
        return None, None, "no publication label, or a selector other than its own viewer"
    if found.name != f"cellxgene-{found.publication_id}":
        return None, None, "its name is not its viewer's canonical Service name"
    record = await _record_for(db, found)
    if found.attempt is not None:
        if record is None:
            return None, None, "no recorded attempt matches its labels"
        # Complete evidence only: the recorded cluster instance and Service UID, both present and both
        # matching. A record missing either (its create reply was lost) is left to an operator.
        if not record.cluster_instance:
            return record, None, "its record has no cluster instance"
        if not record.service_uid:
            return record, None, "its record has no Service UID"
        if current_instance is None:
            return record, None, "the current cluster instance cannot be confirmed"
        if record.cluster_instance != current_instance:
            return record, None, "its record is on another cluster instance"
        if found.uid != record.service_uid:
            return record, None, "its UID is not the recorded one (a replacement)"
        # The recorded identity, unchanged: the adapter rechecks the cluster instance and the UID.
        return record, viewer_workload_for(record), None
    # From before attempts were recorded: the one legacy evidence rule (``_legacy_refusal``).
    why = await _legacy_refusal(db, found.publication_id, found.organization_id)
    if why:
        return None, None, why
    legacy = (
        await db.execute(
            select(CellxgeneViewerWorkload).where(
                CellxgeneViewerWorkload.publication_id == found.publication_id,
                CellxgeneViewerWorkload.attempt == LEGACY_ATTEMPT,
            )
        )
    ).scalar_one_or_none()
    if legacy is not None and legacy.service_uid and legacy.service_uid != found.uid:
        return legacy, None, "its UID is not the one its legacy record holds (a replacement)"
    if current_instance is None:
        return legacy, None, "the current cluster instance cannot be confirmed"
    if legacy is not None and legacy.cluster_instance and legacy.cluster_instance != current_instance:
        return legacy, None, "its legacy record is on another cluster instance"
    if legacy is None:
        org = await _legacy_vouching_organization(db, found.publication_id)
        legacy = CellxgeneViewerWorkload(
            organization_id=org,
            publication_id=found.publication_id,
            attempt=LEGACY_ATTEMPT,
            namespace="bioaf-cellxgene",
            deployment_name=f"cellxgene-{found.publication_id}",
            service_name=found.name,
            state="retained",
            observation={"recorded_by": "compute teardown"},
        )
        db.add(legacy)
        await db.flush()
    # Recorded (committed) before anything is deleted; the winning identity is the one used.
    await _record_identity(db, legacy, service_uid=found.uid, cluster_instance=current_instance)
    if legacy.service_uid != found.uid or legacy.cluster_instance != current_instance:
        return legacy, None, "another worker recorded a different identity for it"
    return legacy, viewer_workload_for(legacy), None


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
        await session.execute(
            select(CellxgeneViewerWorkload.id)
            .where(CellxgeneViewerWorkload.publication_id.in_(pub_ids))
            .order_by(CellxgeneViewerWorkload.id)
            .with_for_update()
        )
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
