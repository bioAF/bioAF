"""Work node service for GCE VM compute sessions (ADR-043).

Manages the lifecycle of SSH-accessible work nodes running as GCE VMs
with Packer-built images and conda environments.
"""

import asyncio
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from datetime import timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.notebook_session import ComputeSession
from app.models.user import User
from app.platform.platform_config_service import PlatformConfigService
from app.services.audit_service import log_action
from app.services.post_commit_events import defer_event
from app.services.event_types import (
    WORK_NODE_LAUNCHED,
    WORK_NODE_STOPPED,
)
from app.services.machine_types import MACHINE_TYPES, get_machine_type
from app.services.session_bucket import _bucket_filter
from app.adapters.registry import get_work_node_adapter
from app.adapters.work_nodes.node_ssh import NODE_TRUST_VERSION, STOP_STATE_UNKNOWN, generate_node_identity
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.launch_scope import owned_environment_version, resolve_launch_scope
from app import runtime

logger = logging.getLogger("bioaf.work_nodes")

DEFAULT_MAX_WORK_NODES_PER_USER = 2
DEFAULT_IDLE_TIMEOUT_HOURS = 24
DEFAULT_BOOT_DISK_GB = 100
DEFAULT_BOOT_DISK_TYPE = "pd-ssd"

# Nodes that may still be running and so count against the per-user limit and the costs view.
ACTIVE_NODE_STATUSES = ("pending", "starting", "running", "stopping", "stop_failed")
# A Stop claim older than this is treated as abandoned (its worker died) and may be retried.
STOP_CLAIM_TTL = timedelta(minutes=15)
# Statuses a Stop may claim from: never a released ('stopped') node.
STOP_CLAIMABLE = ("pending", "starting", "running", "idle", "failed", "stop_failed", "stopping")
# Background idle cleanup retries a kept node this many times, then leaves it for Retry stop.
MAX_BACKGROUND_STOP_ATTEMPTS = 3
# Released nodes' output File work (registration, relocation) is retried this many times by the job.
MAX_FILE_WORK_ATTEMPTS = 10
# How long after a release late shutdown captures are still reconciled (the node's shutdown capture runs
# for at most 5 minutes after the VM begins to stop).
LATE_CAPTURE_WINDOW = timedelta(minutes=15)
# The longest one File work pass may run (inline after a Stop, or in a heartbeat pass).
FILE_WORK_BUDGET = timedelta(minutes=10)
# Inline after a Stop, File work gets this long before the request replies; what remains is the heartbeat's.
INLINE_FILE_WORK_BUDGET = timedelta(seconds=60)


# Background Stops running in this process (node id -> task), bounded so a long save never starves the rest.
BACKGROUND_STOP_CONCURRENCY = 4
_BACKGROUND_STOPS: dict = {}
# Background File work passes running in this process (node id -> task), bounded the same way.
BACKGROUND_FILE_WORK_CONCURRENCY = 4
_BACKGROUND_FILE_WORK: dict = {}
# The one launch advancement pass running in this process (owned background work, never awaited by a
# heartbeat pass, and never started again while it runs).
_BACKGROUND_LAUNCHES: dict = {}

# Work Node launches running in this process (session ids), so a Stop or key check never settles one
# that is still talking to the provider.
_LAUNCHING: set[int] = set()
# Identifies this server process exactly (a pid can be reused; a container start cannot always be read).
_PROCESS_TOKEN = uuid.uuid4().hex


def _settlement_budget(claim) -> float:
    """Seconds a Stop's launch settlement may take: what remains of the attempt (a resumed attempt keeps its
    own start) less the time kept to record its outcome, and never more than a tenth of an attempt."""
    from app.services import work_node_stop

    remaining = (
        claim.started_at
        + work_node_stop.ATTEMPT_BUDGET
        - work_node_stop.FINAL_RECORD_RESERVE
        - datetime.now(timezone.utc)
    ).total_seconds()
    return max(0.0, min(work_node_stop.ATTEMPT_BUDGET.total_seconds() / 10, remaining))


def launch_runner() -> dict:
    """The one runner record of this process, wherever work records its holder (a launch's sender, its readiness
    observer, a read marker's owner): its container, container start, PID, process token and committed backend
    registration generation (``work_node_lifecycle.register_backend``), so the one ownership policy
    (``runner_may_still_run``) reads every record the same way."""
    from app.services.runner_identity import current_runner
    from app.services.work_node_lifecycle import _REGISTERED_BACKEND

    runner = {**current_runner(), "process": _PROCESS_TOKEN}
    if _REGISTERED_BACKEND.get("generation"):
        runner["generation"] = _REGISTERED_BACKEND["generation"]
    return runner


async def _apply_placement(
    adapter,
    session_factory,
    placed,
    *,
    node_id,
    org_id,
    attempt_id,
    target,
    machine,
    ssh_username,
    image_id=None,
    expected_launch=None,
) -> None:
    """Record what the placement loop decided, through the guarded lifecycle writes only."""
    from app.services import work_node_lifecycle as lifecycle
    from app.services import work_node_records as records

    if placed.kind == "created" and placed.instance is not None:
        instance = placed.instance
        bound = await records.bind_instance(
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            instance_name=instance.name,
            zone=instance.zone,
            location=target.location,
            provider_instance_id=instance.provider_instance_id,
            expected_launch=expected_launch,  # the complete evidence the request that made it was sent on
            request=placed.request,  # the created request the reply answered, unchanged
            answer=placed.request,  # recorded with the binding: every later phase requires it unchanged
        )
        if not bound:
            # Another binding is recorded (or the row moved on): this created VM is not the node's. Nothing
            # else is recorded for it here; discovery and Stop work from the recorded binding.
            logger.warning("Work node %s: its created VM conflicts with the recorded binding; not bound", node_id)
            return
        if placed.local:
            # Synchronous (simulated) adapters have nothing to poll: their result is immediate, published only on
            # exactly the binding this bind recorded, and only while the binding owner accepts it (its contract,
            # its recorded answer and correlation).
            decided_on = await lifecycle.current_binding(session_factory, node_id, org_id)
            if (
                decided_on is None
                or decided_on.get("conflict")
                or not records.binding_held(bound, records.binding_doc(decided_on))
            ):
                logger.warning("Work node %s: its binding changed or conflicts; not made available", node_id)
                return
            await records.transition(
                session_factory,
                node_id=node_id,
                org_id=org_id,
                attempt_id=attempt_id,
                from_statuses=("starting",),
                to="running",
                access_url="ssh://127.0.0.1:22",
                binding=decided_on,
            )
            return
        allocation = machine.allocation()
        if lifecycle.mismatch(instance.native_type, allocation):
            decided_on = await lifecycle.current_binding(session_factory, node_id, org_id)
            if decided_on is None or decided_on.get("instance_name") != instance.name:
                return
            await records.transition(
                session_factory,
                node_id=node_id,
                org_id=org_id,
                attempt_id=attempt_id,
                from_statuses=("starting",),
                to="failed",
                failure_reason=lifecycle.FAILURE_REASON_UNKNOWN,
                failure_message=lifecycle._MISMATCH[1],
                binding=decided_on,
            )
            return
        # The same guarded claim as every readiness writer: only while no observer was recorded since the bind (a
        # worker that claimed readiness while this launcher was delayed keeps it, with its deadline).
        claimed = await lifecycle.claim_readiness(
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            created_at=None,
            seen=None,
            expected=bound,  # the binding this launcher recorded: never a binding, status or owner changed since
        )
        if claimed is None or not claimed[1].get("provider_instance_id"):
            # Claimed by another worker, or no immutable ID yet: the background pass completes the binding from
            # settlement, then resumes readiness (nothing is observed or contacted on a name alone).
            return
        deadline, binding = claimed
        lifecycle.start_readiness(
            adapter,
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            binding=binding,
            deadline=deadline,
            ssh_username=ssh_username,
            allocation=allocation,
            expected_image=image_id,
            observer=launch_runner(),  # the identity just committed with the readiness deadline
        )
        return
    failure = lifecycle.failure_for(placed, machine_type=machine.name, region=target.region)
    if failure is not None:
        reason, message = failure
        # Only on the evidence the placement left: a VM another worker bound meanwhile is never failed as unmade.
        decided_on = await lifecycle.current_binding(session_factory, node_id, org_id)
        if decided_on is None or decided_on.get("instance_name"):
            return
        await records.transition(
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            from_statuses=("starting",),
            to="failed",
            failure_reason=reason,
            failure_message=message,
            binding=decided_on,
        )
    # "uncertain": the request stays outstanding and is reconciled; "stopped": the Stop owns the node.


def _staged(uri: str, node_id: int) -> bool:
    return f"/work-node-saves/{int(node_id)}/" in uri


async def _clean_recovery_prefixes(session, storage, node, work: dict, working_bucket: str, *, guard=None) -> list[str]:
    """Remove this save's recorded recovery copies once their published copies are registered.

    Only the exact recorded version of each recovery copy whose publication this pass verified
    (``work["published"]``), each re-proven still at its destination immediately before its source is
    removed, through the shared cleanup protections (``storage_cleanup.remove_unclaimed``), after the VM is
    confirmed gone. Anything else under ``work-node-saves/<session>/`` (a partial copy of an abandoned attempt,
    a late arrival, a replaced version, a copy whose publication is gone) is never deleted here: it is
    returned, for the operator, as retained. A storage failure raises and leaves the work owed.
    """
    from app.adapters.models import ObjectIdentity
    from app.services.session_output_service import SessionOutputService
    from app.services.storage_cleanup import remove_unclaimed
    from app.services.work_node_stop import abandon_relays

    # Relay writers the Stop left open (an interrupted multipart upload or resumable session) are ended
    # first, so nothing more can arrive under the recovery prefix and no upload keeps accruing storage.
    async def owned() -> None:
        if guard is not None:
            await guard()  # before every deletion: a pass that lost the work stops here, effects unmade

    ops = ((node.provider_metadata or {}).get("stop") or {}).get("operations") or []
    await abandon_relays(storage, ops, guard=owned)
    if working_bucket:
        # An interrupted CLI copy leaves an unfinished multipart upload under its own destination: only those
        # prefixes this Stop recorded (each copy's own operation, the VM now gone so none still writes) are
        # cleared, one at a time, under storage write admission. Nothing outside them is touched.
        from app.services.storage_write_admission import background_write

        # Only each copy's own fresh recovery prefix: never the shared usual prefix (other writers, the shutdown
        # capture, use it too, so a prefix alone proves nothing about who left an upload there).
        own = storage.build_uri(working_bucket, f"work-node-saves/{int(node.id)}/")
        recorded = sorted(
            {
                str(op["prefix"])
                for op in ops
                if op.get("kind") in ("dir", "file", "relay") and str(op.get("prefix") or "").startswith(own)
            }
        )
        async with background_write("work-node-cleanup"):
            for scope in recorded:
                await owned()
                await storage.abort_incomplete_uploads(scope)
    published = work.get("published") or {}
    retained: list[str] = []
    removed: set[str] = set()
    for f in work.get("files") or []:
        record = published.get(f["path"])
        if not _staged(f["uri"], node.id) or not isinstance(record, dict):
            continue
        if not await SessionOutputService.publication_holds(storage, record):
            logger.warning("Work node %d: an output's publication changed; recovery copy kept", node.id)
            continue
        pinned = ObjectIdentity(uri=f["uri"], size_bytes=int(f["size"]), version=f["version"])
        await owned()
        outcome = await remove_unclaimed(session, pinned)
        if outcome == "paused":
            raise RuntimeError("storage writes are paused")
        if outcome in ("deleted", "absent"):
            removed.add(f["uri"])
    if working_bucket:
        prefix = storage.build_uri(working_bucket, f"work-node-saves/{int(node.id)}/")
        retained = sorted(o.storage_uri for o in await storage.list_objects(prefix) if o.storage_uri not in removed)
    from app.services.work_node_stop import unsettled_relays

    # A relay writer that could not be ended (its handle unreadable) is listed too: an obligation, not lost.
    retained = sorted(set(retained) | set(unsettled_relays(ops)))
    if retained:
        logger.warning("Work node %d: %d recovery object(s) retained for the operator", node.id, len(retained))
    return retained


def _legacy_capture_trusted(node) -> bool:
    """Whether a node's untagged late objects may still register as its shutdown capture: only a node launched
    before captures were tagged, and only when no interrupted copy ever wrote to the usual prefix (whose
    leftovers would be indistinguishable). A node that tags its captures never needs this."""
    from app.platform.work_node_inventory import binding_of

    binding = binding_of(node)  # the versioned reader: an unreadable journal is never trusted
    if binding.get("conflict") == "journal":
        return False
    metadata = node.provider_metadata or {}
    target = binding.get("target_doc") or {}
    if target.get("capture") == "tagged":
        return False
    # Trusted only after one clean release by this code: no failed or interrupted Stop attempt (a Stop from
    # before the upgrade, or a retried one, may have left copies indistinguishable from a capture), and the
    # usual prefix written by exactly one directory sync that finished.
    if node.stop_attempts or (metadata.get("stop") or {}).get("attempt", {}).get("resumed"):
        return False
    usual = f"/sessions/{int(node.id)}/outputs/"
    ops = (metadata.get("stop") or {}).get("operations") or []
    on_usual = [op for op in ops if op.get("kind") == "dir" and usual in str(op.get("prefix") or "")]
    return len(on_usual) == 1 and on_usual[0].get("state") == "ok"


def _recorded_storage(node) -> dict:
    """The storage the launch bound (its generation and working bucket), from the launch journal's target."""
    from app.platform.work_node_inventory import binding_of

    target = binding_of(node).get("target_doc") or {}  # the versioned reader; unreadable: nothing recorded
    storage = target.get("storage")
    return storage if isinstance(storage, dict) else {}


class StorageGenerationChanged(Exception):
    """The node's launch bound a storage generation that is no longer the installation's."""


async def _recorded_working_bucket(session, node) -> str:
    """The working bucket this node saves to: the one its launch bound (the node was granted that store),
    never a default changed since. Empty (nothing is saved) when the launch's storage generation is no
    longer the installation's. A launch recorded before targets carried storage uses the current setting."""
    try:
        return await _bound_working_bucket(session, node)
    except StorageGenerationChanged:
        logger.warning("Work node %d: its launch's storage generation is no longer current; not saved", node.id)
        return ""


async def _bound_working_bucket(session, node) -> str:
    """The launch's bound working bucket; raises StorageGenerationChanged when that storage was replaced."""
    current = (await PlatformConfigService.get(session, "working_bucket_name") or "").strip()
    current = "" if current == "null" else current
    recorded = _recorded_storage(node)
    if not recorded:
        from app.platform.work_node_inventory import binding_of

        if binding_of(node).get("conflict"):
            return ""  # damaged evidence never selects the configured bucket: nothing is saved
        return current
    generation = (await PlatformConfigService.get(session, "storage_stack_uid") or "").strip()
    if recorded.get("generation") and recorded.get("generation") != generation:
        raise StorageGenerationChanged()
    return str(recorded.get("working_bucket") or "")


async def _config_value(key: str) -> str | None:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        value = (await PlatformConfigService.get(db, key) or "").strip()
    return value if value and value != "null" else None


class _RetriesExhausted(Exception):
    """A background Stop reached its retry bound under its claim: recorded only by the claim's holder."""


@dataclass(frozen=True)
class AttemptPlan:
    """What a Stop claim does to its attempt (``plan_attempt``), written by the claim in the same statement."""

    attempt: dict  # the row's attempt once claimed: resumed, new, or (exhausted) the settled one, finished
    expired: bool = False  # the interrupted attempt ran out of its time and is counted as failed by this claim
    exhausted: bool = False  # background work may not start another attempt: the node waits for Retry stop


def plan_attempt(node, *, takeover: bool, background: bool, now: datetime) -> AttemptPlan:
    """The one decision of a Stop attempt's lifecycle, made under the claim's row lock on the row as committed: an
    interrupted attempt (``takeover``) still inside its time is resumed (its original start, so its deadlines hold);
    one past its time is a failed attempt, counted; then background work past ``MAX_BACKGROUND_STOP_ATTEMPTS`` starts
    none, otherwise a new attempt has fresh time. A VM already proven gone (a valid recorded release proof) is a
    finished release whatever the attempts before it: never counted or exhausted."""
    from app.platform.work_node_journal import parse_time
    from app.services.work_node_stop import ATTEMPT_BUDGET, recorded_release

    current = dict((((node.provider_metadata or {}).get("stop") or {}).get("attempt")) or {})
    started = parse_time(current.get("started_at")) if current else None
    unfinished = bool(current) and not current.get("finished") and started is not None
    if takeover and unfinished and now < started + ATTEMPT_BUDGET:  # type: ignore[operator]
        return AttemptPlan({**current, "resumed": int(current.get("resumed") or 0) + 1})
    released = recorded_release(node, prefix="") is not None
    expired = takeover and unfinished and not released
    settled = {**current, "finished": True, "expired": True} if expired else current
    if background and not released and (node.stop_attempts or 0) + int(expired) >= MAX_BACKGROUND_STOP_ATTEMPTS:
        return AttemptPlan({**settled, "finished": True} if settled else {"finished": True}, expired, True)
    return AttemptPlan({"id": uuid.uuid4().hex, "started_at": now.isoformat()}, expired)


class _FileWorkPassLost(Exception):
    """Another File work pass holds the work now: this pass records nothing more."""


class _OutputsChanged(Exception):
    """An output changed after its version was verified: registration is rolled back, the work stays owed."""


class _NotLaunched(Exception):
    """The launch was refused before anything was sent; its failure is already recorded on the row."""


def _request_from_adapter(entry: dict):
    """An adapter's journal entry (``journal_entry``) as a typed launch request."""
    from app.platform.work_node_journal import LaunchRequest

    state = entry.get("state")
    return LaunchRequest(
        key=str(entry["key"]),
        state="refused" if state == "failed" else state,
        zone=entry.get("zone") or None,
        subnet=entry.get("subnet") or None,
        idempotency=entry.get("client_token") or entry.get("idempotency") or None,
        location=entry.get("project") or entry.get("region") or entry.get("location") or None,
        reason=entry.get("reason") or None,
        operation=entry.get("operation") or None,
        instance_id=entry.get("instance_id") or None,
    )


def _names_other_identities(node) -> bool:
    """Whether the launch names an immutable ID besides the bound one: a proof about the bound VM alone can then never
    speak for it, and the whole launch is settled together (key replacement applies the same rule). A read left open
    on it is not another identity: the bound VM's own observation takes an interrupted one over (``observe_bound``),
    and every release still requires ``covers_bound``."""
    from app.platform.work_node_evidence import identities
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal(node.provider_metadata)
    except JournalError:
        return True
    return bool(identities(journal) - {str(node.provider_instance_id or "")})


class WorkNodeService:
    @staticmethod
    async def _resolve_inputs(session, org_id: int, input_file_ids: list[int] | None) -> tuple[list[dict], dict]:
        """Each input File, its staging entry and the recorded version it will be staged as (the same decision
        download makes, ``servable_version``), with its storage evidence read now, before any lock. A File
        whose stored copy is not what it recorded, or that cannot be read, refuses the launch."""
        from app.adapters.models import (
            StorageAccessDenied,
            StorageObjectNotFound,
            StorageUnavailable,
            UnpinnableVersion,
        )
        from app.adapters.registry import get_storage_adapter
        from app.exceptions import StorageUnavailableError
        from app.models.file import File
        from app.services.file_verification_service import NotServable, servable_version, serving_evidence
        from app.services.notebook_service import _build_relative_path, _resolve_input_file_context

        specs: list[dict] = []
        recorded: dict[int, dict] = {}
        if not input_file_ids:
            return specs, recorded
        rows = (await session.execute(select(File).where(File.id.in_(input_file_ids)))).scalars().all()
        found = {f.id: f for f in rows}
        name_cache = await _resolve_input_file_context(session, found)
        storage = get_storage_adapter()
        for fid in input_file_ids:
            f = found.get(fid)
            if not f or f.organization_id != org_id:
                raise ValidationError(f"File {fid} not found or not accessible")
            evidence = await serving_evidence(session, f)  # what the decision below rests on
            try:
                pinned = await servable_version(session, f, storage)
                # Already the immutable version the node copies (``servable_version`` pins it, once).
                current = pinned is None or await storage.is_current_version(pinned)
            except NotServable:
                current = False
            except UnpinnableVersion:
                raise ValidationError(
                    f"The file {f.filename} is in storage that does not keep versions, so it cannot be used as an input."
                ) from None
            except StorageObjectNotFound:
                raise ValidationError(
                    f"The file {f.filename} is missing from storage, so it cannot be used as an input."
                ) from None
            except (StorageUnavailable, StorageAccessDenied, TimeoutError, OSError):
                raise StorageUnavailableError(
                    f"Storage did not answer for {f.filename}. Try launching again in a few minutes."
                ) from None
            if not current:
                raise ValidationError(
                    f"The file {f.filename} changed since it was registered, so it cannot be used as an input."
                )
            entry = {"file_id": f.id, "gcs_uri": f.storage_uri, "relative_path": _build_relative_path(f, name_cache)}
            if pinned is not None and not storage.is_local:
                entry["version"] = pinned.version
            recorded[f.id] = evidence
            specs.append(entry)
        return specs, recorded

    @staticmethod
    async def _revalidate_inputs(session, recorded: dict) -> None:
        """Under the credential lock: everything each input's eligibility was decided on (``serving_evidence``:
        place, deletion state, verification evidence) is unchanged since its storage was read."""
        from app.models.file import File
        from app.services.file_verification_service import serving_evidence

        for fid, evidence in recorded.items():
            f = (await session.execute(select(File).where(File.id == fid))).scalar_one_or_none()
            if f is None or await serving_evidence(session, f) != evidence:
                raise ConflictError("An input file changed while the work node was being prepared. Try again.")

    @staticmethod
    async def launch_work_node(
        session: AsyncSession,
        user_id: int,
        org_id: int,
        project_id: int | None = None,
        environment_version_id: int = 0,
        machine_type: str = "",
        input_file_ids: list[int] | None = None,
        github_repo_ids: list[int] | None = None,
        experiment_id: int | None = None,
    ) -> ComputeSession:
        # Validate machine type
        runtime.require_admission("work node launch")
        mt = get_machine_type(machine_type)
        if not mt:
            valid_names = sorted(m["name"] for m in MACHINE_TYPES)
            raise ValidationError(f"Invalid machine type: {machine_type}. Valid types: {', '.join(valid_names)}")
        # The same resolution the catalog list uses (step 11): a choice this provider cannot launch at its
        # advertised size is refused, never shrunk, whatever the client sent.
        from app.services.machine_types import resolve_machine, work_node_provider

        machine = resolve_machine(machine_type, work_node_provider())
        if machine is None or not machine.available:
            raise ValidationError(
                f"The machine type {machine_type} is not available on this installation's cloud. "
                "Choose another machine type."
            )

        # Validate environment version is ready and is a work_node environment
        try:
            env_version = await owned_environment_version(session, org_id, environment_version_id)
        except NotFoundError:
            raise ValidationError("Environment version not found") from None
        if env_version.status != "ready":
            raise ValidationError(
                f"Environment version must be in ready status (current: {env_version.status}). "
                "Build the environment first."
            )
        if env_version.environment.environment_type != "work_node":
            raise ValidationError(
                "Only work node environments can be used for work nodes. This environment is configured for notebooks."
            )
        scope = await resolve_launch_scope(session, org_id, project_id=project_id, experiment_id=experiment_id)
        project_id, experiment_id = scope.project_id, scope.experiment_id

        # Require session credentials for SSH
        from app.services.session_credential_service import SessionCredentialService

        # The image is read before any lock is taken: a provider read never holds the credential row.
        from app.services.work_node_images import ImageUnverifiable, resolve_launch_image

        image_refusal: ImageUnverifiable | None = None
        from app.services.image_build_platform import resolve_image_platform
        from app.services.work_node_images import deployment_scope

        try:
            pinned_image = await resolve_launch_image(
                get_work_node_adapter(),
                env_version,
                scope=deployment_scope(await resolve_image_platform(session)),
            )
        except ImageUnverifiable as exc:
            pinned_image, image_refusal = None, exc

        # The private route backend sync will use (plan 03B), read (it may ask the cloud) before any lock is
        # held. A failed private route refuses the launch before anything is recorded or provisioned; it
        # never switches to public sync.
        from app.services.backend_sync_route import ensure_backend_sync_route

        route = await ensure_backend_sync_route(session)

        # Inputs and their storage evidence, read before any lock: a storage read never holds the credential row.
        input_files_spec, input_recorded = await WorkNodeService._resolve_inputs(session, org_id, input_file_ids)

        # The cloud read placement needs (GCE: the region's zones), made before any lock; launch_target below
        # checks it against the deployment configuration it reads then, and makes no cloud request itself.
        placement_discovery = await get_work_node_adapter().launch_discovery({})

        # The credential row stays locked until 'starting' is committed below, so a concurrent key
        # replacement either finishes first (this launch uses the new key) or sees this launch.
        cred = await SessionCredentialService.lock_for_user(session, user_id)
        if not cred:
            raise ValidationError(
                "Session credentials are required for work nodes. "
                "Please set up your session credentials in your profile settings."
            )

        # The Work Node SSH policy this launch applies (plan 03B, D03-5). With a range, login from
        # outside it is key-only, so the user's key is generated now if they have none.
        from app.services.ssh_access_policy import applied_work_node_policy

        ssh_policy = await applied_work_node_policy(session)
        if ssh_policy.ranges:
            owner = await session.get(User, user_id)
            await SessionCredentialService.ensure_login_key(session, cred, owner.email if owner else "")
        elif cred.ssh_public_key or cred.ssh_private_key:
            await SessionCredentialService.ensure_login_key(session, cred, "")
        login_public_key = cred.ssh_public_key if cred.ssh_private_key else None

        # Validate and fetch GitHub repos
        github_repos_data: list[dict] = []
        if github_repo_ids:
            from app.models.github_repo import GitHubRepo

            repo_result = await session.execute(
                select(GitHubRepo).where(
                    GitHubRepo.id.in_(github_repo_ids),
                    GitHubRepo.user_id == user_id,
                )
            )
            repos = list(repo_result.scalars().all())
            found_ids = {r.id for r in repos}
            missing = set(github_repo_ids) - found_ids
            if missing:
                raise ValidationError(f"GitHub repos not found: {missing}")
            github_repos_data = [{"git_ssh_url": r.git_ssh_url, "display_name": r.display_name} for r in repos]

        # Git server trust for the node's clones (plan 03C): shipped GitHub keys plus approved hosts.
        from app.platform.git_trust import trust_for_repositories

        git_trust = await trust_for_repositories(session, [r["git_ssh_url"] for r in github_repos_data])
        if git_trust.untrusted_hosts:
            logger.warning(
                "A connected code repository needs a security setting: no approved host key for %s",
                ", ".join(sorted(f"{h}:{p}" for h, p in git_trust.untrusted_hosts)),
            )

        # Check concurrent work node quota
        max_nodes = await WorkNodeService._get_max_nodes_per_user(session)
        running_count_result = await session.execute(
            select(func.count(ComputeSession.id)).where(
                ComputeSession.user_id == user_id,
                ComputeSession.session_type == "ssh",
                ComputeSession.status.in_(ACTIVE_NODE_STATUSES),
            )
        )
        running_count = running_count_result.scalar() or 0
        if running_count >= max_nodes:
            raise ConflictError(
                f"Concurrent work node limit reached ({max_nodes}). "
                "Stop an existing work node before launching a new one."
            )

        # Generate heartbeat token
        heartbeat_token = secrets.token_urlsafe(32)

        # The inputs were resolved, with their storage evidence, before the credential row was locked;
        # their recorded evidence is revalidated here, under the lock (``_revalidate_inputs``).
        await WorkNodeService._revalidate_inputs(session, input_recorded)

        # Create session record
        compute_session = ComputeSession(
            user_id=user_id,
            organization_id=org_id,
            session_type="ssh",
            project_id=project_id,
            experiment_id=experiment_id,
            environment_version_id=environment_version_id,
            machine_type=machine_type,
            data_mount_paths=input_file_ids or [],
            github_repo_ids=github_repo_ids or [],
            resource_profile="custom",
            # The resolved machine's own size, the same figures the catalog listed and the allocation records.
            cpu_cores=machine.native_cpu,
            memory_gb=machine.native_memory,
            status="pending",
            started_at=datetime.now(timezone.utc),
            heartbeat_token=heartbeat_token,
            # Set only by an authenticated report (step 11): a new node awaits its first one.
            heartbeat_at=None,
            login_key_fingerprint=SessionCredentialService.key_fingerprint(login_public_key),
            ssh_policy_revision=ssh_policy.revision,
        )
        session.add(compute_session)
        await session.flush()

        # Look up working bucket and SA email for GCS mounts
        config_map = await PlatformConfigService.get_many(
            session,
            [
                "working_bucket_name",
                "notebook_runner_sa_email",
                "gcp_project_id",
                "gcp_zone",
                "work_node_boot_disk_gb",
                "work_node_boot_disk_type",
                "storage_stack_uid",
            ],
        )

        # Extract conda env name from definition
        conda_env_name = "bioaf"
        if env_version.definition_format == "conda":
            try:
                import yaml

                data = yaml.safe_load(env_version.definition_content)
                conda_env_name = data.get("name", "bioaf") if data else "bioaf"
            except Exception:
                pass

        # Build environment label for MOTD
        env_label = f"{env_version.environment.name} v{env_version.version_number}.{env_version.build_number}"

        # Launch via the Work Node adapter
        reserved = False
        try:
            adapter = get_work_node_adapter()
            # The image is pinned before anything is reserved or sent (step 11): the recorded, verified build,
            # or a legacy reference that resolves to exactly one owned image. Never the newest namesake.
            image = pinned_image
            if image_refusal is not None or image is None:
                from app.adapters.failure_classification import FAILURE_REASON_UNKNOWN

                compute_session.status = "failed"
                compute_session.failure_reason = FAILURE_REASON_UNKNOWN
                compute_session.failure_message = (
                    "This environment's work node image could not be verified, so nothing was launched. "
                    "Rebuild the environment version, then launch again."
                )
                logger.warning(
                    "Work node %d not launched: image %s (%s)",
                    compute_session.id,
                    getattr(image_refusal, "reason", "unverifiable"),
                    env_version.id,
                )
                raise _NotLaunched from None
            vm_spec: dict = {
                "session_id": compute_session.id,
                # The session's organization, so the readiness poller can scope its update to it.
                "organization_id": compute_session.organization_id,
                "user_id": user_id,
                "machine_type": machine_type,
                # The resolved native machine: the one machine decision the adapters act on.
                "native_machine_type": machine.native_type,
                **image.as_spec(),
                "input_files": input_files_spec,
                "heartbeat_token": heartbeat_token,
                "session_credentials": {
                    "username": cred.username,
                    "password_hash": cred.password_hash,
                },
                "ssh_public_key": cred.ssh_public_key,
                "ssh_private_key": cred.ssh_private_key,
                # The user's own public key for login to this, their own, node (never another user's).
                "login_public_key": login_public_key,
                "ssh_policy": ssh_policy.as_spec(),
                "github_repos": github_repos_data,
                "git_known_hosts": git_trust.known_hosts,
                "git_untrusted_hosts": sorted(f"{h}:{p}" for h, p in git_trust.untrusted_hosts),
                "conda_env_name": conda_env_name,
                "environment_label": env_label,
            }

            bucket_name = (config_map.get("working_bucket_name") or "").strip()
            if bucket_name and bucket_name != "null":
                vm_spec["working_bucket"] = bucket_name

            sa_email = (config_map.get("notebook_runner_sa_email") or "").strip()
            if sa_email and sa_email != "null":
                vm_spec["service_account_email"] = sa_email

            gcp_project = (config_map.get("gcp_project_id") or "").strip()
            if gcp_project and gcp_project != "null":
                vm_spec["gcp_project_id"] = gcp_project

            gcp_zone = (config_map.get("gcp_zone") or "").strip()
            if gcp_zone and gcp_zone != "null":
                vm_spec["gcp_zone"] = gcp_zone

            disk_gb_raw = (config_map.get("work_node_boot_disk_gb") or "").strip()
            try:
                vm_spec["boot_disk_gb"] = (
                    int(disk_gb_raw) if disk_gb_raw and disk_gb_raw != "null" else DEFAULT_BOOT_DISK_GB
                )
            except ValueError:
                vm_spec["boot_disk_gb"] = DEFAULT_BOOT_DISK_GB
            compute_session.requested_disk_gb = vm_spec["boot_disk_gb"]

            disk_type = (config_map.get("work_node_boot_disk_type") or "").strip()
            vm_spec["boot_disk_type"] = disk_type if disk_type and disk_type != "null" else DEFAULT_BOOT_DISK_TYPE

            # GPU accelerator info (GCE attaches it; on EC2 the GPU ships with the instance type)
            if machine.accelerator_type:
                vm_spec["accelerator_type"] = machine.accelerator_type
                vm_spec["accelerator_count"] = machine.gpu_count

            # Commit 'starting' before launching. The GCE adapter kicks off a
            # background readiness poll that can mark the session 'running' (on
            # its own DB session) within seconds. If the row is not committed
            # first, that poll's UPDATE matches no row; and if this request
            # re-writes status afterward, it clobbers the poll's 'running' back
            # to 'starting', leaving the node stuck in 'starting' though the VM
            # is up.
            # Durable trust (plan 03A): the backend sync key and the node's server identity are
            # generated and committed with 'starting', before the provider call, so any worker
            # can save this node's outputs after a restart. Only public halves and the node's own
            # host key travel to the node; the sync private key stays encrypted on this row.
            compute_session.sync_route = route["route"]
            vm_spec["sync_route"] = route["route"]
            if route.get("network"):
                vm_spec["network"] = route["network"]
            if route.get("tag"):
                vm_spec["sync_tag"] = route["tag"]
            if route.get("security_group"):
                vm_spec["backend_sync_security_group"] = route["security_group"]

            identity = generate_node_identity()
            compute_session.sync_private_key = identity.sync_private_key
            compute_session.host_public_key = identity.host_public_key
            compute_session.launch_attempt_id = uuid.uuid4().hex
            compute_session.node_trust_version = NODE_TRUST_VERSION
            vm_spec["sync_public_key"] = identity.sync_public_key
            vm_spec["host_private_key"] = identity.host_private_key
            vm_spec["host_public_key"] = identity.host_public_key
            vm_spec["launch_attempt_id"] = compute_session.launch_attempt_id

            # Where this launch may place its VM: one fresh, verified deployment snapshot, bound to the launch.
            target = await adapter.launch_target(vm_spec, discovery=placement_discovery)

            # Each provider request is journalled before it is sent (with the process running it), so
            # a Stop or key replacement after a restart settles from the provider's record of it.
            from app.platform.work_node_journal import JOURNAL_KEY, new_journal

            compute_session.provider_metadata = {
                **(compute_session.provider_metadata or {}),
                "allocation": machine.allocation(),
                JOURNAL_KEY: new_journal(
                    runner=launch_runner(),
                    reserved_at=datetime.now(timezone.utc),
                    target={
                        **target.to_dict(),
                        # Bound once with the placement: later operations use these, never current defaults.
                        "image": {"id": image.image_id},
                        "storage": {
                            "generation": (config_map.get("storage_stack_uid") or "").strip(),
                            "working_bucket": bucket_name,
                        },
                        # This node's shutdown capture tags what it writes (a node launched before has none).
                        "capture": "tagged",
                    },
                ).to_dict(),
            }
            compute_session.status = "starting"
            from app.services import work_node_records as _records

            # The launch's complete contract, captured from what this reservation commits (never re-read after
            # it) and recorded with it (``reservation``): every send, bind, discovery and readiness result, Stop
            # and report then requires the row to still match it.
            expected_launch = _records.launch_doc_of(compute_session)
            compute_session.provider_metadata = {
                **compute_session.provider_metadata,
                JOURNAL_KEY: {**compute_session.provider_metadata[JOURNAL_KEY], "reservation": expected_launch},
            }
            await session.commit()
            reserved = True

            from app.database import async_session_factory
            from app.services import work_node_lifecycle as lifecycle

            node_id, node_org, attempt_id = (
                compute_session.id,
                compute_session.organization_id,
                compute_session.launch_attempt_id,
            )
            try:
                _LAUNCHING.add(node_id)
                placed = await lifecycle.place(
                    adapter,
                    async_session_factory,
                    node_id=node_id,
                    org_id=node_org,
                    attempt_id=attempt_id,
                    vm_spec=vm_spec,
                    target=target,
                    expected_launch=expected_launch,
                )
            finally:
                _LAUNCHING.discard(node_id)
            await _apply_placement(
                adapter,
                async_session_factory,
                placed,
                node_id=node_id,
                org_id=node_org,
                attempt_id=attempt_id,
                target=target,
                machine=machine,
                ssh_username=cred.username,
                image_id=image.image_id,
                expected_launch=expected_launch,
            )
        except _NotLaunched:
            pass
        except Exception as e:
            logger.error("Failed to launch work node %d: %s", compute_session.id, type(e).__name__)
            message = str(e) if isinstance(e, ValidationError) else "The work node could not be launched."
            from app.adapters.failure_classification import FAILURE_REASON_UNKNOWN

            if not reserved:
                compute_session.status = "failed"
                compute_session.failure_reason = FAILURE_REASON_UNKNOWN
                compute_session.failure_message = message
            else:
                from app.database import async_session_factory
                from app.services import work_node_records as records

                from app.services import work_node_lifecycle as _lifecycle

                # After the reservation only a guarded write: a Stop that won keeps its state, and a launch the
                # heartbeat recovered (bound) meanwhile is never failed by this handler. Decided on the row as it
                # stands now, and written only while it still is exactly that, unbound.
                decided_on = await _lifecycle.current_binding(
                    async_session_factory, compute_session.id, compute_session.organization_id
                )
                if decided_on is not None and not decided_on.get("instance_name"):
                    await records.transition(
                        async_session_factory,
                        node_id=compute_session.id,
                        org_id=compute_session.organization_id,
                        attempt_id=compute_session.launch_attempt_id,
                        from_statuses=("starting",),
                        to="failed",
                        failure_reason=FAILURE_REASON_UNKNOWN,
                        failure_message=message,
                        binding=decided_on,
                    )
        if reserved:
            await session.refresh(compute_session)

        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="work_node",
            entity_id=compute_session.id,
            action="launch",
            details={
                "machine_type": machine_type,
                "environment_version_id": environment_version_id,
                "project_id": project_id,
                "github_repo_ids": github_repo_ids or [],
                "status": compute_session.status,
            },
        )

        defer_event(
            session,
            WORK_NODE_LAUNCHED,
            {
                "event_type": WORK_NODE_LAUNCHED,
                "org_id": org_id,
                "user_id": user_id,
                "target_user_id": user_id,
                "entity_type": "work_node",
                "entity_id": compute_session.id,
                "title": "Work node launched",
                "message": f"Work node launched with {machine_type}",
                "summary": f"Work node {compute_session.id} launched",
            },
        )

        return compute_session

    @staticmethod
    async def stop_work_node(
        session: AsyncSession,
        session_id: int,
        user_id: int,
        *,
        org_id: int,
    ) -> ComputeSession:
        """Save the node's outputs, then delete it; keep it and say why when either is not confirmed.

        Retry stop is the same call. A Stop already in progress on another request answers 409.
        """
        compute_session = await WorkNodeService.get_work_node(session, session_id, org_id=org_id)
        if not compute_session:
            raise NotFoundError("Work node not found")
        old_status = compute_session.status
        if old_status == "stopped":
            return compute_session  # already released: nothing to claim, nothing changes
        # The status the claim replaced (read under the row lock in the claim's own transaction): whether this
        # Stop takes another one over, never the status read before it.
        prior = await WorkNodeService._claim_stop(session, compute_session)
        if prior is None:
            raise ConflictError("This work node is already stopping. Try again shortly.")
        await WorkNodeService._finish_stop(session, compute_session, actor_user_id=user_id, old_status=prior)
        await session.refresh(compute_session)  # the committed outcome, whoever recorded it
        if compute_session.status == "stopping":
            # Displaced: another worker owns this Stop now and its outcome is not recorded yet.
            raise ConflictError("This work node is already stopping. Try again shortly.")
        return compute_session

    @staticmethod
    async def _claim_stop(session: AsyncSession, node: ComputeSession, *, background: bool = False) -> str | None:
        """Atomically mark the node 'stopping' unless another Stop holds a fresh claim. Commits. Returns the status
        the claim replaced (read under the row's lock in the same transaction, so a Stop begun by another worker
        just before is seen and taken over), or None when not claimed.

        The claim and its attempt are one write: the attempt this Stop runs (``plan_attempt``, decided on the row
        read under that lock: resumed, new, or none once background retries are exhausted) and any interrupted
        attempt it counts as failed are recorded in the same statement, so no crash can leave a claim without its
        attempt or grant a resumed Stop fresh time.

        The claim write requires the complete binding ``node`` was selected with (``binding_guard``): a VM replaced
        (or any launch evidence changed) between the selection and the claim is never claimed. ``node`` becomes
        the row exactly as this claim write left it (``RETURNING``, in the same statement): its claim
        (``stop_claimed_at``) and binding are the ones this Stop won, never a later reader's view of a successor's
        claim or a replaced VM."""
        from sqlalchemy import bindparam, literal_column
        from sqlalchemy.dialects.postgresql import JSONB

        from app.platform.work_node_inventory import binding_of
        from app.services.work_node_records import binding_guard

        selected = binding_guard(binding_of(node))
        locked = (
            await session.execute(
                select(ComputeSession)
                .where(
                    ComputeSession.id == node.id,
                    ComputeSession.organization_id == node.organization_id,
                    ComputeSession.session_type == "ssh",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked is None:
            await session.commit()
            return None
        # Every decision is made on the facts read under the lock, at the time the lock was granted (a claim that
        # waited for it never resumes an attempt that expired meanwhile).
        now = datetime.now(timezone.utc)
        prior = locked.status
        interrupted = ((((locked.provider_metadata or {}).get("stop") or {}).get("attempt")) or {}).get("id")
        plan = plan_attempt(locked, takeover=prior == "stopping", background=background, now=now)
        empty = literal_column("'{}'::jsonb")
        metadata = func.coalesce(ComputeSession.provider_metadata, empty).op("||")(
            func.jsonb_build_object(
                "stop",
                func.coalesce(ComputeSession.provider_metadata["stop"], empty).op("||")(
                    func.jsonb_build_object("attempt", bindparam("attempt", plan.attempt, type_=JSONB))
                ),
            )
        )
        claim = await session.execute(
            update(ComputeSession)
            .where(
                ComputeSession.id == node.id,
                ComputeSession.organization_id == node.organization_id,
                ComputeSession.session_type == "ssh",
                ComputeSession.status.in_(STOP_CLAIMABLE),
                or_(
                    ComputeSession.status != "stopping",
                    ComputeSession.stop_claimed_at.is_(None),
                    ComputeSession.stop_claimed_at < now - STOP_CLAIM_TTL,
                ),
                selected,
            )
            .values(
                status="stopping",
                stop_claimed_at=now,
                provider_metadata=metadata,
                stop_attempts=func.coalesce(ComputeSession.stop_attempts, 0) + int(plan.expired),
            )
            .returning(ComputeSession)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        claimed = claim.scalars().first()
        if claimed is not None and plan.expired:
            await log_action(
                session,
                user_id=claimed.user_id,  # the node's owner: the interrupted attempt's, whoever claims after it
                entity_type="work_node",
                entity_id=claimed.id,
                action="stop_failed",
                details={
                    "reason": "attempt_expired",
                    "attempt": claimed.stop_attempts,
                    "attempt_id": interrupted,  # the attempt that expired, never the one replacing it
                },
                previous_value={"status": "stopping"},
            )
            logger.warning("Work node %d: an interrupted Stop attempt ran out of time; counted as failed", claimed.id)
        await session.commit()
        return prior if claimed is not None else None

    @staticmethod
    async def launch_outcome(node: ComputeSession):
        """The settled outcome of a launch attempt whose instance was never recorded (LaunchOutcome): the
        lifecycle's one settlement (``work_node_lifecycle.settled_outcome``), never from elapsed time."""
        from app.database import async_session_factory
        from app.platform.work_node_inventory import LaunchOutcome
        from app.services.work_node_lifecycle import SETTLE_READ_TIMEOUT, coordinated_settlement, settled_outcome

        # Another read in flight (its marker on the launch) leaves it unknown, and the key is kept.
        adapter = get_work_node_adapter()
        outcome = await coordinated_settlement(
            async_session_factory,
            node,
            lambda budget: settled_outcome(adapter, node, timeout=budget),
            budget=SETTLE_READ_TIMEOUT,
        )
        return outcome if outcome is not None else LaunchOutcome("unknown")

    @staticmethod
    async def _bind_unrecorded_launch(
        session: AsyncSession, node: ComputeSession, *, budget: float
    ) -> tuple[str | None, dict | None]:
        """Settle a launch whose provider result was never recorded, through the lifecycle's one settlement.

        Returns (failure, settled): failure None when this settlement bound the node (``settled``: the exact
        binding it recorded) or proved no VM was made; otherwise a stop failure reason, and the node keeps its
        credentials.
        """
        from app.database import async_session_factory
        from app.services.work_node_lifecycle import NothingMade, coordinated_settlement, settle_unbound
        from app.platform.work_node_inventory import binding_of
        from app.services.work_node_records import binding_doc, binding_held

        adapter = get_work_node_adapter()
        settled = await coordinated_settlement(
            async_session_factory,
            node,
            lambda remaining: settle_unbound(adapter, async_session_factory, node, timeout=remaining),
            budget=budget,
        )
        await session.refresh(node)
        if isinstance(settled, dict):
            return None, settled
        if settled == "removed":
            return None, {"removed": True}  # accounted for by the caller, never as "nothing was made"
        if isinstance(settled, NothingMade):
            if not binding_held(settled.evidence, binding_doc(binding_of(node))):
                # Evidence arrived after the verdict was reached (a late reply, another read): that verdict no longer
                # stands, and the launch is reconciled again before anything is released.
                logger.warning(
                    "Work node %d: its launch evidence changed after it settled to nothing; keeping it", node.id
                )
                return STOP_STATE_UNKNOWN, None
            return None, None
        logger.info("Work node %d: its launch has no settled outcome yet; keeping it", node.id)
        return STOP_STATE_UNKNOWN, None

    @staticmethod
    async def _account_removal(node: ComputeSession, claim):
        """The release accounting of VMs proven deleted outside bioAF (the launch's recorded removal): its durable
        proof and the save it leaves owed, nothing deleted. None when no valid removal is recorded."""
        from app.platform.work_node_inventory import binding_of, removal_release_proof
        from app.platform.work_node_journal import JournalError, read_journal
        from app.services import work_node_stop
        from app.services.work_node_records import binding_doc

        try:
            journal = read_journal(node.provider_metadata)
        except JournalError:
            return None
        removal = journal.removal if journal is not None else None
        if removal is None:
            return None
        from app.platform.work_node_evidence import proof_covers

        if not proof_covers(removal.ids, journal):
            # The launch has named another identity since the removal was proven (a late reply, another read): the
            # same coverage rule ``released_record`` applies to the proof, enforced before it is written.
            logger.warning("Work node %d: its removal does not cover every identity; keeping it", node.id)
            return None
        # The removal this Stop's own settlement recorded (a guarded journal write) is now part of the binding every
        # later write of this Stop is guarded by, exactly as a settled bind is.
        claim.binding = binding_doc(binding_of(node))
        gap = "vm_removed_before_save"
        await claim.store_part(
            "gone", removal_release_proof(removal, at=datetime.now(timezone.utc).isoformat(), evidence_gap=gap)
        )
        return work_node_stop.StopResult(None, evidence_gap=gap)

    @staticmethod
    async def _finish_stop(
        session: AsyncSession,
        node: ComputeSession,
        *,
        actor_user_id: int,
        old_status: str,
        stopped_event: tuple[str, str, str] | None = None,
        background: bool = False,
    ) -> bool:
        """Run the provider save-then-delete for a claimed node and record the truthful outcome.

        Returns True when the node is stopped. On any kept outcome the node stays 'stop_failed'
        with its sync credential, save obligation and no stopped timestamp or event.
        """
        working_bucket = await _recorded_working_bucket(session, node)

        from app.adapters.registry import get_storage_adapter
        from app.database import async_session_factory
        from app.services import work_node_stop

        claim = work_node_stop.StopClaim(
            async_session_factory,
            node.id,
            node.organization_id,
            held=node.stop_claimed_at,  # type: ignore[arg-type]
        )
        claim.takeover = old_status == "stopping"
        from app.platform.work_node_inventory import binding_of as _bound
        from app.services.work_node_records import binding_doc as _doc_of

        # Every write of this Stop, the final record included, is guarded by the complete binding it began on.
        claim.binding = _doc_of(_bound(node))
        # Durable release evidence first (the one check, ``released_record``): a VM already proven gone is a
        # finished release whatever the attempts before it, never another failure or an exhausted retry.
        prefix = (
            get_storage_adapter().build_uri(working_bucket, f"sessions/{node.id}/outputs/") if working_bucket else ""
        )
        released = work_node_stop.recorded_release(node, prefix=prefix)
        attempt: dict | None = None
        outcome = released or work_node_stop.StopResult(None)
        # One decision for a lost guard anywhere in this Stop (the expired attempt's record, the new attempt,
        # settlement, release): every guarded write requires the claim and binding this Stop's claim write won.
        claimed_attempt = dict((((node.provider_metadata or {}).get("stop") or {}).get("attempt")) or {})
        try:
            if released is None and claimed_attempt.get("finished"):
                # The claim found background retries exhausted (``plan_attempt``) and started no attempt: the node
                # waits for its owner's Retry stop, recorded like every other Stop outcome, only while this worker
                # still holds the claim (``_still_claimed``).
                raise _RetriesExhausted()
            attempt = work_node_stop.begin_attempt(node, claim)
            # The claim's binding changes only to the exact binding a settlement this Stop itself made recorded
            # (returned by its guarded write); any other binding found later ends the Stop without touching a VM.
            settled: dict | None = None
            from app.platform.work_node_inventory import vm_evidence

            evidence = vm_evidence(node)
            if released is None and evidence == "unresolved":
                # A VM may exist that this row cannot name: kept, its key with it (the one shared decision).
                logger.warning("Work node %d records VM evidence it cannot act on; keeping it", node.id)
                outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)
            if released is None and evidence == "bound" and _names_other_identities(node):
                # The launch has named another VM than the bound one (an observation since the bind): the bound VM is
                # never released alone. Every identity is settled together; only a removal proven for all of them
                # (an operator's reconciliation) releases, otherwise the node is kept with its keys.
                evidence = "removed"
            if released is None and evidence in ("unbound_launch", "removed"):
                # The launch was committed before the provider call; a restart can lose the result.
                # Only the provider can say whether a VM exists, so ask it before anything is discarded (a recorded
                # removal is confirmed the same way: a VM seen again contradicts it and keeps the node).
                unresolved, settled = await WorkNodeService._bind_unrecorded_launch(
                    session, node, budget=_settlement_budget(claim)
                )
                if not unresolved and settled is None:
                    # Settled to nothing made: the journal writes that settlement made itself (its read marker, the
                    # evidence it persisted, each guarded by what it read) are part of the binding this Stop is
                    # guarded by from here, as a settled bind or a removal is.
                    claim.binding = _doc_of(_bound(node))
                if unresolved:
                    outcome = work_node_stop.StopResult(unresolved)
                elif isinstance(settled, dict) and settled.get("removed"):
                    # The removal this settlement recorded: released only with a proof covering every identity.
                    settled = None
                    outcome = await WorkNodeService._account_removal(node, claim) or work_node_stop.StopResult(
                        STOP_STATE_UNKNOWN
                    )
            from app.platform.work_node_inventory import binding_of

            # A simulated node has no VM to settle (baseline ones never recorded an immutable ID): released below.
            simulated = bool(binding_of(node).get("simulated"))
            if (
                released is None
                and not simulated
                and node.gce_instance_name
                and not node.provider_instance_id
                and not outcome.stop_failure
            ):
                from app.services.work_node_lifecycle import complete_partial_binding, coordinated_settlement

                adapter = get_work_node_adapter()
                completed = await coordinated_settlement(
                    async_session_factory,
                    node,
                    lambda budget: complete_partial_binding(adapter, async_session_factory, node, timeout=budget),
                    budget=_settlement_budget(claim),
                )
                await session.refresh(node)
                if isinstance(completed, dict) and completed.get("removed"):
                    # A name-only (earlier release) binding whose VM was proven deleted: the same removal accounting.
                    outcome = await WorkNodeService._account_removal(node, claim) or work_node_stop.StopResult(
                        STOP_STATE_UNKNOWN
                    )
                elif isinstance(completed, dict):
                    settled = completed
                else:
                    outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)
            accounted = outcome.evidence_gap == "vm_removed_before_save"  # a recorded removal: nothing left to release
            if released is None and node.gce_instance_name and not outcome.stop_failure and not accounted:
                try:
                    await session.refresh(node)
                    from app.platform.work_node_inventory import binding_of as _binding_of
                    from app.services.work_node_records import binding_doc, binding_held

                    # The binding this Stop may release: the one it began on, or exactly the one its own verified
                    # settlement recorded, still held (``binding_held``). From here every write through the release
                    # requires the row as it now stands (``claim.binding``), and the release acts on that row.
                    expected = settled if settled is not None else claim.binding
                    current = binding_doc(_binding_of(node))
                    if not binding_held(expected, current):
                        raise work_node_stop.ClaimLost()  # changed since: handled as a changed binding
                    claim.binding = current
                    claim.vm = node.provider_instance_id or None
                    outcome = await work_node_stop.release(
                        node,
                        adapter=get_work_node_adapter(),
                        storage=get_storage_adapter(),
                        working_bucket=working_bucket,
                        claim=claim,
                    )
                except work_node_stop.ClaimLost:
                    raise  # decided below, with every other step of this Stop
                except Exception:
                    logger.exception("Stopping work node %d raised; keeping it", node.id)
                    outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)

        except _RetriesExhausted:
            # No VM is touched: only the claim itself must still be this worker's.
            claim.binding = None
            claim.vm = None
            if not await WorkNodeService._still_claimed(session, node, claim):
                logger.warning("Stop of work node %d was taken over; leaving it to its new owner", claim.node_id)
                return False
            # Why it waits: the attempt this claim counted as expired is decided on the row like every expired
            # attempt (``decided_on_row``); otherwise the last attempt's recorded outcome stands.
            kept = work_node_stop.decided_on_row(
                node,
                work_node_stop.StopResult(
                    node.stop_failure or STOP_STATE_UNKNOWN, expired=bool(claimed_attempt.get("expired"))
                ),
                prefix=prefix,
            )
            node.status = "stop_failed"
            node.stop_failure = kept.stop_failure or node.stop_failure or STOP_STATE_UNKNOWN
            node.stop_claimed_at = None
            await session.commit()
            logger.warning("Work node %d: background Stop attempts exhausted; left for Retry stop", claim.node_id)
            return False
        except work_node_stop.ClaimLost:
            await session.rollback()
            # The full guard failed. Checked as a claim alone (its binding and VM cleared): still this worker's,
            # the binding changed (or became unreadable) and the Stop ends in the recoverable failure with its key
            # kept, nothing more done to any VM; otherwise another worker owns the Stop and nothing is recorded.
            claim.binding = None
            claim.vm = None
            if await WorkNodeService._still_claimed(session, node, claim):
                logger.warning("Work node %d: its binding changed during the Stop; keeping it", claim.node_id)
                outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)
            else:
                logger.warning("Stop of work node %d was taken over; leaving it to its new owner", claim.node_id)
                return False
        except Exception:
            # Any other failure of a step (a settlement, a removal's accounting, a write whose reply was lost): the
            # same guarded finalization below decides on the row what it committed.
            logger.exception("Stopping work node %d raised; deciding on its recorded state", claim.node_id)
            await session.rollback()
            outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)

        # Every outcome is recorded only while this worker still holds the claim.
        node_id = claim.node_id  # never read from the row after a rollback expired it
        if not await WorkNodeService._still_claimed(session, node, claim):
            if claim.binding is None and claim.vm is None:
                logger.warning("Stop of work node %d lost its claim; its outcome is not recorded", node_id)
                return False
            # The full guard failed: either another worker owns the Stop, or the claim is still this one's and
            # the binding it released changed meanwhile. Checked as a claim alone, the latter records the
            # recoverable failure (never left `stopping`, never recorded stopped on another binding).
            claim.binding = None
            claim.vm = None
            if not await WorkNodeService._still_claimed(session, node, claim):
                logger.warning("Stop of work node %d lost its claim; its outcome is not recorded", node_id)
                return False
            logger.warning("Work node %d: its binding changed before the Stop's outcome was recorded", node_id)
            outcome = work_node_stop.StopResult(STOP_STATE_UNKNOWN)
        # Decided on the row just locked and refreshed: its committed release proof and Stop state, not this worker's
        # replies alone.
        outcome = work_node_stop.decided_on_row(node, outcome, prefix=prefix)

        if attempt is not None:
            await work_node_stop.finish_attempt(session, node, attempt)
        if outcome.stop_failure:
            node.status = "stop_failed"
            node.stop_failure = outcome.stop_failure
            node.stop_attempts = (node.stop_attempts or 0) + 1
            node.stop_claimed_at = None
            await session.flush()
            await log_action(
                session,
                user_id=actor_user_id,
                entity_type="work_node",
                entity_id=node.id,
                action="stop_failed",
                details={"reason": outcome.stop_failure, "attempt": node.stop_attempts},
                previous_value={"status": old_status},
            )
            await session.commit()
            logger.warning("Work node %d kept after Stop: %s", node.id, outcome.stop_failure)
            return False

        if outcome.prefix:
            node.gcs_output_prefix = outcome.prefix
        # Released: the File work is recorded as owed with the release, then done (or retried by the job).
        from app.services.work_node_records import merge_metadata

        await merge_metadata(
            session,
            node_id=node.id,
            org_id=node.organization_id,
            key="file_work",
            value={
                "state": "pending",
                "attempts": 0,
                "files": [f.to_dict() for f in outcome.files],
                "evidence_gap": outcome.evidence_gap,
                # Late shutdown captures are reconciled until LATE_CAPTURE_WINDOW after this.
                "released_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        node.status = "stopped"
        node.stopped_at = datetime.now(timezone.utc)
        node.stop_failure = None
        node.stop_claimed_at = None
        # Saving and deletion are confirmed: the backend sync secret is no longer needed.
        node.sync_private_key = None
        await session.flush()

        await log_action(
            session,
            user_id=actor_user_id,
            entity_type="work_node",
            entity_id=node.id,
            action="stop",
            details={"machine_type": node.machine_type},
            previous_value={"status": old_status},
        )

        event_type, title, message = stopped_event or (
            WORK_NODE_STOPPED,
            "Work node stopped",
            f"Work node {node.id} stopped",
        )
        defer_event(
            session,
            event_type,
            {
                "event_type": event_type,
                "org_id": node.organization_id,
                "user_id": actor_user_id,
                "target_user_id": node.user_id,
                "entity_type": "work_node",
                "entity_id": node.id,
                "title": title,
                "message": message,
                "summary": message if event_type != WORK_NODE_STOPPED else f"Work node {node.id} stopped",
            },
        )
        await session.commit()
        # Inline after a Stop only briefly (the request's reply is waiting): the rest is the heartbeat's.
        await WorkNodeService.bounded_file_work(
            session, node.id, organization_id=node.organization_id, budget=INLINE_FILE_WORK_BUDGET
        )
        return True

    @staticmethod
    async def _still_claimed(session: AsyncSession, node: ComputeSession, claim) -> bool:
        """Lock the row and confirm this worker's Stop claim is still the live one (the full claim guard:
        this claim, fresh, inside its attempt's time, for its attempt and bound VM)."""
        from app.services.work_node_records import hold_stop_claim

        # The claim's own identifiers: the row may have been expired by a rollback just before this check.
        if not await hold_stop_claim(session, node_id=claim.node_id, org_id=claim.org_id, **claim.guard()):
            await session.rollback()
            return False
        await session.refresh(node)
        return True

    @staticmethod
    async def bounded_file_work(
        session: AsyncSession, node_id: int, *, organization_id: int, budget: timedelta | None = None
    ) -> bool:
        """``settle_file_work`` within ``FILE_WORK_BUDGET``: a slow store never holds a Stop's reply or a
        heartbeat pass. Cut off, the work stays owed (counted as one failed attempt) for the next pass."""

        import uuid

        from app.services.work_node_records import write_file_work

        pass_id = uuid.uuid4().hex
        try:
            return await asyncio.wait_for(
                WorkNodeService.settle_file_work(session, node_id, organization_id=organization_id, pass_id=pass_id),
                timeout=(budget or FILE_WORK_BUDGET).total_seconds(),
            )
        except TimeoutError:
            await session.rollback()
            row = (
                await session.execute(
                    select(ComputeSession)
                    .where(ComputeSession.id == node_id, ComputeSession.organization_id == organization_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            work = dict(((row.provider_metadata or {}) if row else {}).get("file_work") or {})
            attempts = int(work.get("attempts") or 0) + 1
            state = "pending" if attempts < MAX_FILE_WORK_ATTEMPTS else "exhausted"
            logger.warning(
                "Output File work for work node %d ran out of time (attempt %d, %s)", node_id, attempts, state
            )
            # Only under this call's own pass: if a successor holds the work now, its claim and counts stand.
            if await write_file_work(
                session,
                node_id=node_id,
                org_id=organization_id,
                pass_id=pass_id,
                value={**work, "state": state, "attempts": attempts, "last_error": "TimeoutError", "pass": None},
            ):
                await session.commit()
            else:
                await session.rollback()
            return False

    @staticmethod
    async def settle_file_work(
        session: AsyncSession, node_id: int, *, organization_id: int, pass_id: str | None = None
    ) -> bool:
        """Register and move a released node's outputs from its committed inventory (step 11, 6.6).

        The work is durable (``provider_metadata["file_work"]``) from the moment the release is recorded,
        so a failure here, or a restart, leaves it for the job's bounded retries. Late writes under the
        session prefix (the shutdown capture) are reconciled from a fresh listing, separately from the
        committed inventory. A File error never leads to another VM operation. True when done.
        """
        from app.platform.work_node_journal import parse_time
        from app.services.session_output_service import SessionOutputService

        node = (
            await session.execute(
                select(ComputeSession)
                .where(ComputeSession.id == node_id, ComputeSession.organization_id == organization_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        work = dict((node.provider_metadata or {}).get("file_work") or {}) if node else {}
        if node is None or work.get("state") not in ("pending", "cleanup", "late"):
            return True
        import uuid

        from app.services.work_node_records import claim_file_work, write_file_work

        # One pass at a time (a Stop's own pass and a heartbeat pass may meet): every write of this pass is
        # guarded by its claim, so a displaced pass changes nothing.
        pass_id = pass_id or uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        claimed_work = await claim_file_work(
            session,
            node_id=node.id,
            org_id=node.organization_id,
            pass_id=pass_id,
            now=now,
            stale_before=now - FILE_WORK_BUDGET,
        )
        if claimed_work is None:
            await session.rollback()
            return False
        await session.commit()
        work = claimed_work  # exactly what the claim saw (retries, phases), never the earlier read

        async def require_pass(lock: bool = False) -> None:
            """Before every effect (publication, registration, relocation, cleanup): this pass still owns the
            work. ``lock``: held until the caller's next commit, so the effect commits under that proof."""
            from app.services.work_node_records import holds_file_work

            if not await holds_file_work(
                session, node_id=node.id, org_id=node.organization_id, pass_id=pass_id, lock=lock
            ):
                raise _FileWorkPassLost()

        async def store(value: dict) -> None:
            if not await write_file_work(
                session, node_id=node.id, org_id=node.organization_id, pass_id=pass_id, value=value
            ):
                raise _FileWorkPassLost()

        try:
            working_bucket = await _bound_working_bucket(session, node)
        except StorageGenerationChanged:
            # The storage this node saved to was replaced: nothing is published, registered, moved or removed
            # from a store the installation no longer owns. The record stays for the operator.
            logger.warning("Work node %d: its storage generation changed; outputs not registered", node.id)
            await store({**work, "state": "exhausted", "last_error": "storage_generation_changed", "pass": None})
            await session.commit()
            return False
        try:
            from app.adapters.registry import get_storage_adapter

            storage = get_storage_adapter()
            committed = {f["uri"]: f for f in work.get("files") or []}
            listed = []
            listing_failed = None
            if working_bucket:
                try:
                    listed = await storage.list_objects(storage.build_uri(working_bucket, f"sessions/{node.id}/"))
                except Exception as exc:
                    # The committed inventory is registered anyway; late writes are reconciled on a retry.
                    listing_failed = type(exc).__name__
            unsafe: list[str] = []
            # A copy verified under a recovery prefix is published at the session's own path first (never
            # registered where it was staged): create-only from its pinned version, in the results store. An
            # earlier pass's publication is re-proven every pass, so cleanup never trusts a path alone.
            # In the late window the saved inventory is registered and moved already: only new captures remain.
            late_only = work.get("state") == "late"
            staged = [] if late_only else [f for f in committed.values() if _staged(f["uri"], node.id)]
            published: dict[str, dict] = {}
            if staged:
                results_bucket = (await _config_value("results_bucket_name")) or ""
                if results_bucket:
                    await require_pass()
                    published, refused = await SessionOutputService.publish_recovered(
                        session,
                        session_id=node.id,
                        organization_id=node.organization_id,
                        results_bucket=results_bucket,
                        files=staged,
                        previous=dict(work.get("published") or {}),
                        guard=require_pass,
                    )
                    unsafe += refused
                else:
                    unsafe += [f["path"] for f in staged]
            # The registration decision for saved files is the output service's (staged copies at their
            # publication only; a saved path only while it holds the saved version).
            # Outputs an earlier pass registered (and perhaps moved) are done: the File is their owner now.
            done_paths = await SessionOutputService.registered_paths(session, node.id, node.organization_id)
            saved, refused_saves = await SessionOutputService.saved_entries(
                storage,
                []
                if late_only
                else [
                    f
                    for f in committed.values()
                    if f["path"] not in unsafe and f"outputs/{f['path']}" not in done_paths
                ],
                published,
                recovered=lambda f: _staged(f["uri"], node.id),
            )
            unsafe += refused_saves
            saved_paths = {f"outputs/{f['path']}" for f in committed.values()}
            entries = saved + await SessionOutputService.late_captures(
                # Late writes are only the node's own shutdown capture, never at a saved path.
                storage,
                [o for o in listed if o.storage_uri not in committed],
                session_id=node.id,
                excluded=saved_paths,
                untagged_allowed=_legacy_capture_trusted(node),
            )
            if entries:
                await require_pass()
                await SessionOutputService.register_outputs(
                    session,
                    session_id=node.id,
                    organization_id=node.organization_id,
                    project_id=node.project_id,
                    experiment_id=node.experiment_id,
                    user_id=node.user_id,
                    gcs_files=entries,
                    source_type="work_node_output",
                )
                # Re-proven after registration: an object replaced since its version was checked is never
                # moved or treated as saved; the work stays owed (its File waits on the verified version).
                changed = await SessionOutputService.still_verified(storage, entries)
                if changed:
                    unsafe += changed
                    raise _OutputsChanged(f"{len(changed)} output(s) changed after verification")
                # The registration is its own phase: committed before anything moves, so a failed move never
                # takes back the Files (and their ownership) of copies already published. Committed together
                # with a guarded write of the work, so a pass that lost ownership registers nothing.
                await store({**work, "registered": True})
                await session.commit()
            results_bucket = (await PlatformConfigService.get(session, "results_bucket_name") or "").strip()
            if working_bucket and results_bucket and results_bucket != "null":
                await require_pass()
                try:
                    node.gcs_output_prefix = await SessionOutputService.move_outputs_to_results_bucket(
                        session,
                        session_id=node.id,
                        working_bucket=working_bucket,
                        results_bucket=results_bucket,
                        organization_id=node.organization_id,
                        guard=require_pass,
                        commit_each=True,
                    )
                except RuntimeError:
                    # Some moved, some not: the moved ones are kept (committed), the rest stay owed.
                    await session.commit()
                    unsafe.append("relocation")
            work = {**work, "published": published or dict(work.get("published") or {})}
            if listing_failed is not None or unsafe:
                # Keep what was registered, moved and published; the rest stays owed (verified copies kept).
                await store(work)
                await session.commit()
                raise RuntimeError(
                    f"listing {listing_failed}"
                    if listing_failed
                    else f"{len(unsafe)} output(s) have no safe destination"
                )
            if work.get("state") != "late":
                work = {**work, "state": "cleanup"}
                await store(work)
                await session.commit()
                work = {
                    **work,
                    "retained": await _clean_recovery_prefixes(
                        session, storage, node, work, working_bucket, guard=require_pass
                    ),
                }
            elif working_bucket:
                # Late passes list the recovery prefixes again: anything that arrived since (a retired writer's
                # last object) is retained for the operator too, never silently left out.
                prefix = storage.build_uri(working_bucket, f"work-node-saves/{int(node.id)}/")
                late_objects = {o.storage_uri for o in await storage.list_objects(prefix)}
                work = {**work, "retained": sorted(set(work.get("retained") or []) | late_objects)}
            # A shutdown capture can arrive after the VM is confirmed gone: late objects are reconciled again
            # on each pass until LATE_CAPTURE_WINDOW after the release, then the work is done.
            released = parse_time(work.get("released_at"))
            late = released is not None and datetime.now(timezone.utc) < released + LATE_CAPTURE_WINDOW
            await store({**work, "state": "late" if late else "done", "pass": None})
            await session.commit()
            return True
        except _FileWorkPassLost:
            await session.rollback()
            logger.warning("Output File work for work node %d was taken over by another pass", node_id)
            return False
        except Exception as exc:
            await session.rollback()
            attempts = int(work.get("attempts") or 0) + 1
            state = "pending" if attempts < MAX_FILE_WORK_ATTEMPTS else "exhausted"
            logger.warning(
                "Output File work for work node %d failed (attempt %d, %s): %s",
                node_id,
                attempts,
                state,
                type(exc).__name__,
            )
            failed = {**work, "state": state, "attempts": attempts, "last_error": type(exc).__name__, "pass": None}
            if not await write_file_work(
                session, node_id=node_id, org_id=organization_id, pass_id=pass_id, value=failed
            ):
                await session.rollback()  # another pass owns it now: its own outcome stands
                return False
            await session.commit()
            return False

    @staticmethod
    async def list_work_nodes(
        session: AsyncSession,
        org_id: int,
        user_id: int | None = None,
        status: str | None = None,
        bucket: str | None = None,
    ) -> tuple[list[ComputeSession], int]:
        query = (
            select(ComputeSession)
            .options(
                selectinload(ComputeSession.user),
                selectinload(ComputeSession.project),
                selectinload(ComputeSession.experiment),
            )
            .where(
                ComputeSession.organization_id == org_id,
                ComputeSession.session_type == "ssh",
            )
        )
        count_query = select(func.count(ComputeSession.id)).where(
            ComputeSession.organization_id == org_id,
            ComputeSession.session_type == "ssh",
        )

        if user_id:
            query = query.where(ComputeSession.user_id == user_id)
            count_query = count_query.where(ComputeSession.user_id == user_id)
        if status:
            query = query.where(ComputeSession.status == status)
            count_query = count_query.where(ComputeSession.status == status)

        bucket_filter = _bucket_filter(ComputeSession, bucket)
        if bucket_filter is not None:
            query = query.where(bucket_filter)
            count_query = count_query.where(bucket_filter)

        query = query.order_by(ComputeSession.created_at.desc())

        result = await session.execute(query)
        sessions = list(result.scalars().all())

        count_result = await session.execute(count_query)
        total = count_result.scalar() or 0

        return sessions, total

    @staticmethod
    async def get_work_node(
        session: AsyncSession,
        session_id: int,
        *,
        org_id: int,
    ) -> ComputeSession | None:
        """The work node with this id in this Organization, or None.

        A node in another Organization is indistinguishable from a missing one.
        """
        result = await session.execute(
            select(ComputeSession)
            .options(
                selectinload(ComputeSession.user),
                selectinload(ComputeSession.project),
                selectinload(ComputeSession.experiment),
            )
            .where(
                ComputeSession.id == session_id,
                ComputeSession.organization_id == org_id,
                ComputeSession.session_type == "ssh",
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def record_heartbeat(
        session: AsyncSession,
        session_id: int,
        token: str,
        *,
        ssh_policy_status: str | None = None,
    ) -> bool:
        """Validate the heartbeat token and record the node's report (its liveness and, when known, the login policy
        it applied) through the one guarded reporting write, re-checked on the row as committed: a heartbeat that
        waited on a Stop that recorded the node stopped writes nothing. True when recorded."""
        from app.services.work_node_records import HEARTBEAT_STATUSES, record_node_report

        received_at = datetime.now(timezone.utc)  # the receipt, before any wait: it dates this heartbeat's policy
        row = (
            await session.execute(
                select(ComputeSession.organization_id, ComputeSession.heartbeat_token).where(
                    ComputeSession.id == session_id,
                    ComputeSession.session_type == "ssh",
                    ComputeSession.status.in_(HEARTBEAT_STATUSES),
                )
            )
        ).first()
        if row is None or not secrets.compare_digest(row.heartbeat_token or "", token):
            return False
        return await record_node_report(
            session,
            node_id=session_id,
            org_id=row.organization_id,
            received_at=received_at,
            policy=ssh_policy_status,
        )

    @staticmethod
    async def check_heartbeat_timeouts(
        session: AsyncSession,
        idle_timeout_hours: int | None = None,  # unused: silence never stops a node (2026-11-25)
    ) -> None:
        """Background work node cleanup: finish interrupted Stops and retry failed ones.

        A running node is never stopped for missing heartbeats (owner decision 2026-11-25).
        A node whose requested Stop failed stays 'stop_failed'; cleanup retries it a bounded
        number of times, then leaves it for its owner's Retry stop.
        """
        try:
            # Unfinished launches first (step 11): resume or expire readiness, bounded discovery.
            from app.database import async_session_factory
            from app.services import work_node_lifecycle

            WorkNodeService._schedule_launch_advance(work_node_lifecycle, async_session_factory)
            # Released nodes whose output File work is still owed (bounded retries, never a VM operation).
            owed = (
                await session.execute(
                    select(ComputeSession.id, ComputeSession.organization_id).where(
                        ComputeSession.session_type == "ssh",
                        ComputeSession.status == "stopped",
                        ComputeSession.provider_metadata["file_work"]["state"].astext.in_(
                            ("pending", "cleanup", "late")
                        ),
                    )
                )
            ).all()
            for owed_id, owed_org in owed:
                # Bounded owned background work: a slow store never holds up reports or other nodes.
                WorkNodeService._schedule_file_work(owed_id, owed_org)
            result = await session.execute(
                select(ComputeSession).where(
                    ComputeSession.session_type == "ssh",
                    or_(
                        ComputeSession.status.in_(["running", "starting", "stopping"]),
                        (ComputeSession.status == "stop_failed")
                        & (ComputeSession.stop_attempts < MAX_BACKGROUND_STOP_ATTEMPTS),
                    ),
                )
            )
            active_nodes = list(result.scalars().all())
            now = datetime.now(timezone.utc)

            for node in active_nodes:
                if node.status == "stopping":
                    # A Stop someone asked for, interrupted (for example by a restart) after its
                    # claim was committed: resume it once the claim has expired, whatever the
                    # heartbeat, so it ends stopped or stop_failed with Retry stop.
                    claimed = node.stop_claimed_at
                    if claimed is not None and claimed.tzinfo is None:
                        claimed = claimed.replace(tzinfo=timezone.utc)
                    if claimed is not None and claimed >= now - STOP_CLAIM_TTL:
                        continue
                    logger.info("Resuming an interrupted Stop of work node %d", node.id)
                    WorkNodeService._schedule_stop(node.id, node.organization_id, "stopping")
                    continue

                if node.status != "stop_failed":
                    # Missing heartbeats are not evidence of idleness (owner decision 2026-11-25):
                    # a network fault or a node that cannot report must not stop work in progress.
                    continue
                # A Stop someone asked for that kept the node: retried here a bounded number of
                # times (the query's stop_attempts bound), then left for its owner's Retry stop.
                logger.info("Retrying the failed Stop of work node %d", node.id)
                WorkNodeService._schedule_stop(node.id, node.organization_id, "stop_failed")

            await session.flush()
            await session.commit()

            if active_nodes:
                logger.info("Heartbeat check: %d SSH sessions checked", len(active_nodes))

        except Exception as e:
            logger.error("Heartbeat timeout check failed: %s", e)

    @staticmethod
    def _schedule_stop(node_id: int, org_id: int, old_status: str) -> bool:
        """Run one background Stop as owned work (``runtime.spawn``), at most ``BACKGROUND_STOP_CONCURRENCY``
        at a time and one per node, so a long save never delays reports, launches or other Stops. A node
        not scheduled now (all slots busy) is picked up by a later pass. True when it was scheduled."""
        from app import runtime

        for done in [k for k, t in _BACKGROUND_STOPS.items() if t.done()]:
            _BACKGROUND_STOPS.pop(done, None)
        if node_id in _BACKGROUND_STOPS or len(_BACKGROUND_STOPS) >= BACKGROUND_STOP_CONCURRENCY:
            return False
        task = runtime.spawn(WorkNodeService._background_stop(node_id, org_id, old_status), role="work-node-stop")
        _BACKGROUND_STOPS[node_id] = task

        def finished(_task, n: int = node_id) -> None:
            _BACKGROUND_STOPS.pop(n, None)

        task.add_done_callback(finished)
        return True

    @staticmethod
    def _schedule_launch_advance(lifecycle, session_factory) -> bool:
        """Advance unfinished launches as owned background work: a slow provider read (each bounded) never
        holds up the heartbeat pass, and a pass still running is never started a second time."""
        from app import runtime

        running = _BACKGROUND_LAUNCHES.get("pass")
        if running is not None and not running.done():
            return False

        async def run() -> None:
            try:
                await lifecycle.advance_launches(get_work_node_adapter(), session_factory)
            except Exception:
                logger.exception("Advancing unfinished work node launches raised")

        task = runtime.spawn(run(), role="work-node-launches")
        _BACKGROUND_LAUNCHES["pass"] = task
        task.add_done_callback(
            lambda done: _BACKGROUND_LAUNCHES.pop("pass", None) if _BACKGROUND_LAUNCHES.get("pass") is done else None
        )
        return True

    @staticmethod
    def _schedule_file_work(node_id: int, org_id: int) -> bool:
        """Run one node's owed File work as owned background work, one per node, at most
        ``BACKGROUND_FILE_WORK_CONCURRENCY`` at a time (the rest wait for a later pass)."""
        from app import runtime

        if node_id in _BACKGROUND_FILE_WORK or len(_BACKGROUND_FILE_WORK) >= BACKGROUND_FILE_WORK_CONCURRENCY:
            return False

        async def run() -> None:
            from app.database import async_session_factory

            try:
                async with async_session_factory() as db:
                    await WorkNodeService.bounded_file_work(db, node_id, organization_id=org_id)
            except Exception:
                logger.exception("Background File work of work node %d raised; the next pass retries", node_id)

        task = runtime.spawn(run(), role="work-node-file-work")
        _BACKGROUND_FILE_WORK[node_id] = task

        def finished(_task, n: int = node_id) -> None:
            _BACKGROUND_FILE_WORK.pop(n, None)

        task.add_done_callback(finished)
        return True

    @staticmethod
    async def _background_stop(node_id: int, org_id: int, old_status: str) -> None:
        """One scheduled Stop on its own session: claimed afresh, then finished (or left for the next pass)."""
        from app.database import async_session_factory

        try:
            async with async_session_factory() as session:
                node = (
                    await session.execute(
                        select(ComputeSession).where(
                            ComputeSession.id == node_id, ComputeSession.organization_id == org_id
                        )
                    )
                ).scalar_one_or_none()
                if node is None or node.status != old_status:
                    return
                if (
                    old_status == "stop_failed"
                    and plan_attempt(node, takeover=False, background=True, now=datetime.now(timezone.utc)).exhausted
                ):
                    return  # rechecked when the Stop runs (the claim's own decision), not only when scheduled
                prior = await WorkNodeService._claim_stop(session, node, background=True)
                if prior is not None:
                    await WorkNodeService._finish_stop(
                        session, node, actor_user_id=node.user_id, old_status=prior, background=True
                    )
        except Exception:
            logger.exception("Background Stop of work node %d raised; the next pass retries", node_id)

    @staticmethod
    async def drain_background_stops() -> None:
        """Wait for the background Stops running now (tests and shutdown)."""

        registries = (_BACKGROUND_STOPS, _BACKGROUND_FILE_WORK, _BACKGROUND_LAUNCHES)
        while True:
            # Finished work is pruned here, never left to its done callback's timing.
            for registry in registries:
                for key in [k for k, t in registry.items() if t.done()]:
                    registry.pop(key, None)
            pending = [t for registry in registries for t in registry.values()]
            if not pending:
                return
            await asyncio.wait(pending)

    @staticmethod
    async def _get_max_nodes_per_user(session: AsyncSession) -> int:
        value = await PlatformConfigService.get(session, "work_node_max_per_user")
        if value is not None:
            try:
                return int(value)
            except (ValueError, TypeError):
                pass
        return DEFAULT_MAX_WORK_NODES_PER_USER

    @staticmethod
    async def _get_idle_timeout(session: AsyncSession) -> int:
        value = await PlatformConfigService.get(session, "work_node_idle_timeout_hours")
        if value is not None:
            try:
                return int(value)
            except (ValueError, TypeError):
                pass
        return DEFAULT_IDLE_TIMEOUT_HOURS
