"""bioAF's hold on a module's Terraform remote-state lock.

Terraform 1.17.2 never reports the ID of a lock it takes, so a lock Terraform itself left behind
cannot be proved to belong to a bioAF child. bioAF therefore takes the lock itself: it commits a claim
recording the lock ID it is about to use, writes the backend's own lock object (the same key and JSON
format Terraform writes) with a create-only condition, runs its Terraform children with ``-lock=false``,
and releases the lock only with a provider-enforced condition on the exact object it observed.
External Terraform runs and a manual ``terraform force-unlock`` see an ordinary Terraform lock.

Releasing needs two independent proofs: that every Terraform child under the claim exited (the
caller's ``exit_proof``), and that the current lock object is this claim's (its payload carries the
claim's unique lock ID at the claim's exact backend identity). Without both nothing is deleted. Every
release is conditioned on the observed object, so a lock another writer took in the meantime is never
removed, and a reply that may have been lost is resolved by reading the lock again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.exceptions import ConflictError, StateError

logger = logging.getLogger("bioaf.terraform_lock")

# Terraform's only workspace bioAF uses; the executor's environment never selects another.
DEFAULT_WORKSPACE = "default"

# A module is one directory name under the cloud's modules root.
_MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,99}$")

# A Terraform lock payload is a few hundred bytes; anything larger is not one bioAF will act on.
PAYLOAD_MAX_BYTES = 4096
# The longest bioAF waits for one provider call. The call's own budget is shorter (S3 bounded client,
# GCS timeouts); a delete still running after this is tracked by the storage workers, so exclusion is
# kept until it ends.
CALL_TIMEOUT_SECONDS = 90
# Reads of the lock after a release whose reply was lost.
READBACK_ATTEMPTS = 2

# The Terraform operation each bioAF command records in the lock, as Terraform names them.
_OPERATION_TYPE = {"plan": "OperationTypePlan", "apply": "OperationTypeApply", "destroy": "OperationTypeApply"}

# Claims whose lock write is still running in this process. Only that write's own reconciliation may
# settle them: anything else answers BUSY, because the write can still create the lock afterwards. (A
# crash ends the write with the process, so after a restart every claim is settleable again.)
_acquiring: set[int] = set()

# What can prove that every Terraform child under a claim exited.
EXIT_PROOFS = ("exited", "not_started", "stopped", "container_restart", "operator")


class LockTargetUnavailable(StateError):
    """The installation's state backend cannot be identified exactly, so no lock is touched."""

    code = "terraform_lock_target_unavailable"


class StateLocked(ConflictError):
    """Another writer holds the module's Terraform state lock; bioAF did not take it."""

    code = "terraform_state_locked"


class LockClaimUnresolved(ConflictError):
    """An earlier bioAF claim on this lock is not settled, so no new claim can be made."""

    code = "terraform_lock_unresolved"


class LockNotTaken(StateError):
    """bioAF could not confirm taking the lock; nothing Terraform ran."""

    code = "terraform_lock_not_taken"


class Outcome(str, Enum):
    """What recovery found or did for one claim. Only the completed outcomes settle it."""

    NO_LOCK = "no_lock"  # nothing is current at the lock key
    RELEASED = "released"  # this claim's lock was removed and confirmed gone
    FOREIGN = "foreign"  # another writer's lock is current; this claim's is not there
    NOT_ACQUIRED = "not_acquired"  # the create-only write was refused: another lock was there
    OWNED_ACTIVE = "owned_active"  # this claim's lock, but no proof that its Terraform exited
    CHANGED = "changed"  # the lock changed during release and could not be read again
    MALFORMED = "malformed"  # the lock object is not a Terraform lock bioAF can verify
    INSPECTION_DENIED = "inspection_denied"
    UNAVAILABLE = "unavailable"  # the lock could not be read (provider error or timeout)
    RELEASE_DENIED = "release_denied"
    UNCERTAIN = "uncertain"  # a release may have applied and the lock could not be read again
    TARGET_CHANGED = "target_changed"  # the configured backend is no longer the claim's
    BUSY = "busy"  # the claim's lock write, or another recovery of it, is still running

    @property
    def completed(self) -> bool:
        return self in COMPLETED


COMPLETED = frozenset({Outcome.NO_LOCK, Outcome.RELEASED, Outcome.FOREIGN, Outcome.NOT_ACQUIRED})

# Operator-facing next action for each unresolved outcome.
NEXT_ACTION = {
    Outcome.OWNED_ACTIVE: "Confirm that the Terraform process that took this lock has stopped, then recover the "
    "operation.",
    Outcome.CHANGED: "Recover the operation again; bioAF reads the lock again before changing anything.",
    Outcome.MALFORMED: "The lock object is not one bioAF can verify. Review it and release it only if it belongs to "
    "this operation (docs/operations/terraform-lock-recovery.md).",
    Outcome.INSPECTION_DENIED: "bioAF is not allowed to read the lock. Check the application's access to the state "
    "bucket, then recover the operation again.",
    Outcome.UNAVAILABLE: "The lock could not be read. Recover the operation again once the storage service answers.",
    Outcome.RELEASE_DENIED: "bioAF is not allowed to delete the lock. Check the application's access to the state "
    "bucket, then recover the operation again.",
    Outcome.UNCERTAIN: "bioAF could not confirm whether the lock was released. Recover the operation again; it reads "
    "the lock before changing anything.",
    Outcome.TARGET_CHANGED: "The installation's Terraform state location changed since the lock was taken. Review "
    "the lock at its recorded location (docs/operations/terraform-lock-recovery.md).",
    Outcome.BUSY: "bioAF is still taking or releasing this lock. Wait for it, then check again.",
}


@dataclass(frozen=True)
class LockTarget:
    """One module's remote state and its lock object, as ``terraform init`` configures them."""

    provider: str
    # The cloud account (AWS) or project (GCP) the installation runs in.
    scope: str
    bucket: str
    module: str
    workspace: str
    state_key: str
    lock_key: str
    # The ``Path`` Terraform records in this backend's lock payload.
    payload_path: str

    @property
    def reference(self) -> str:
        """A sanitized reference to the lock object, for operators and logs."""
        return f"{self.provider}:{self.bucket}/{self.lock_key}"

    def same_backend(self, other: LockTarget) -> bool:
        return (self.provider, self.scope, self.bucket, self.lock_key, self.payload_path) == (
            other.provider,
            other.scope,
            other.bucket,
            other.lock_key,
            other.payload_path,
        )


def require_module_name(module_name: str | None) -> str:
    if not isinstance(module_name, str) or not _MODULE_NAME.match(module_name):
        raise LockTargetUnavailable("The Terraform module name is not valid, so its state lock is not touched.")
    return module_name


# ---------------------------------------------------------------------------
# the lock object
# ---------------------------------------------------------------------------


def lock_payload(
    target: LockTarget, lock_id: str, *, command: str, info: str, who: str, version: str, created: datetime
) -> bytes:
    """The JSON Terraform's ``statemgr.LockInfo`` marshals to, in its field order."""
    return json.dumps(
        {
            "ID": lock_id,
            "Operation": _OPERATION_TYPE[command],
            "Info": info,
            "Who": who,
            "Version": version,
            "Created": created.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "Path": target.payload_path,
        },
        separators=(",", ":"),
    ).encode()


class LockState(str, Enum):
    ABSENT = "absent"
    VALID = "valid"
    MALFORMED = "malformed"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class LockObservation:
    """One read of the lock key. Never carries the payload's ``Who`` or ``Info`` (user and host names)."""

    state: LockState
    lock_id: str | None = None
    operation: str | None = None
    created: str | None = None
    # The provider condition naming exactly the observed object (``etag:...``, ``generation:...``).
    condition: str | None = None

    @property
    def unlock_id(self) -> str | None:
        """The ID ``terraform force-unlock`` takes for this lock: the generation on GCS, else the payload ID."""
        if self.condition and self.condition.startswith("generation:"):
            return self.condition.partition(":")[2]
        return self.lock_id

    def public(self) -> dict:
        return {
            "state": self.state.value,
            "lock_id": self.lock_id,
            "unlock_id": self.unlock_id,
            "operation": self.operation,
            "created": self.created,
            "version": self.condition,
        }


def parse_payload(target: LockTarget, data: bytes, condition: str) -> LockObservation:
    """A valid observation only for a Terraform lock payload for exactly this state."""
    try:
        body = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return LockObservation(LockState.MALFORMED, condition=condition)
    lock_id = body.get("ID") if isinstance(body, dict) else None
    if not isinstance(lock_id, str) or not 0 < len(lock_id) <= 64 or body.get("Path") != target.payload_path:
        return LockObservation(LockState.MALFORMED, condition=condition)
    operation = body.get("Operation")
    created = body.get("Created")
    return LockObservation(
        LockState.VALID,
        lock_id=lock_id,
        operation=operation if isinstance(operation, str) else None,
        created=created if isinstance(created, str) else None,
        condition=condition,
    )


def state_store():
    """The object store holding the installation's Terraform state (the state guard's)."""
    from app.services import terraform_state_guard

    return terraform_state_guard.state_store()


async def observe(target: LockTarget) -> LockObservation:
    """Read the lock key once: absent, a valid Terraform lock for this state, or why it cannot be verified."""
    from app.adapters.models import ObjectTooLarge, StorageAccessDenied, StorageObjectNotFound

    store = state_store()
    uri = store.build_uri(target.bucket, target.lock_key)
    try:
        current = await asyncio.wait_for(store.read_current(uri, max_bytes=PAYLOAD_MAX_BYTES), CALL_TIMEOUT_SECONDS)
    except StorageObjectNotFound:
        return LockObservation(LockState.ABSENT)
    except ObjectTooLarge:
        return LockObservation(LockState.MALFORMED)
    except StorageAccessDenied:
        return LockObservation(LockState.DENIED)
    except Exception as exc:  # noqa: BLE001 - a changed, timed-out or failed read is unreadable
        logger.warning("Could not read the Terraform lock %s (error_type=%s)", target.reference, type(exc).__name__)
        return LockObservation(LockState.UNAVAILABLE)
    return parse_payload(target, current.data, current.condition)


# ---------------------------------------------------------------------------
# claims
# ---------------------------------------------------------------------------


def _session_factory():
    from app import database

    return database.async_session_factory


def _now() -> datetime:
    return datetime.now(timezone.utc)


def target_of(claim) -> LockTarget:
    return LockTarget(
        provider=claim.provider,
        scope=claim.scope,
        bucket=claim.bucket,
        module=claim.module,
        workspace=claim.workspace,
        state_key=claim.state_key,
        lock_key=claim.lock_key,
        payload_path=claim.payload_path,
    )


async def _record(claim_id: int, **values) -> None:
    from app.models.terraform_lock_claim import TerraformLockClaim

    async with _session_factory()() as session:
        await session.execute(update(TerraformLockClaim).where(TerraformLockClaim.id == claim_id).values(**values))
        await session.commit()


async def _claim_status(claim_id: int) -> str | None:
    from app.models.terraform_lock_claim import TerraformLockClaim

    async with _session_factory()() as session:
        return await session.scalar(select(TerraformLockClaim.status).where(TerraformLockClaim.id == claim_id))


async def _unresolved_claim(target: LockTarget):
    from app.models.terraform_lock_claim import TerraformLockClaim

    async with _session_factory()() as session:
        return (
            await session.execute(
                select(TerraformLockClaim).where(
                    TerraformLockClaim.bucket == target.bucket,
                    TerraformLockClaim.lock_key == target.lock_key,
                    TerraformLockClaim.status != "settled",
                )
            )
        ).scalar_one_or_none()


def _blocker_message(target: LockTarget, blocker: LockObservation) -> str:
    detail = ""
    if blocker.state is LockState.VALID:
        detail = f" (lock ID {blocker.unlock_id}"
        if blocker.operation:
            detail += f", {blocker.operation}"
        if blocker.created:
            detail += f", taken {blocker.created}"
        detail += ")"
    return (
        f"The {target.module} Terraform state is locked by another writer{detail}, so nothing was run. Wait for that "
        "writer to finish. If an earlier bioAF release or an interrupted run left the lock behind, an administrator "
        "can review and release it (docs/operations/terraform-lock-recovery.md)."
    )


async def claim(target: LockTarget, *, command: str, operation_id: int | None, run_id: int | None) -> int:
    """Commit bioAF's intent to lock ``target`` for one command; return the claim ID. Nothing is written.

    Recorded before ``terraform init``, which may leave the backend's own init lock if the process dies:
    the claim keeps the module and backend findable for recovery even when the run row is never committed.
    Raises LockClaimUnresolved while an earlier claim on this lock is unsettled.
    """
    from app.models.terraform_lock_claim import TerraformLockClaim
    from app.services.runner_identity import current_runner

    if command not in _OPERATION_TYPE:
        raise ValueError(f"Unknown Terraform command {command!r}")
    async with _session_factory()() as session:
        row = TerraformLockClaim(
            operation_id=operation_id,
            run_id=run_id,
            command=command,
            provider=target.provider,
            scope=target.scope,
            bucket=target.bucket,
            module=target.module,
            workspace=target.workspace,
            state_key=target.state_key,
            lock_key=target.lock_key,
            payload_path=target.payload_path,
            lock_id=str(uuid.uuid4()),
            runner=current_runner(),
            status="preparing",
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            pending = await _unresolved_claim(target)
            owner = f" by Operation #{pending.operation_id}" if pending and pending.operation_id else ""
            raise LockClaimUnresolved(
                f"An earlier bioAF run{owner} may still hold the {target.module} Terraform state lock, and its "
                "recovery is not finished. Nothing was run: recover that operation first."
            ) from None
        return row.id


async def acquire(
    target: LockTarget,
    *,
    command: str,
    operation_id: int | None,
    run_id: int | None,
    terraform_version: str,
) -> int:
    """Claim and take ``target``'s lock in one step (no ``terraform init`` between); return the claim ID."""
    claim_id = await claim(target, command=command, operation_id=operation_id, run_id=run_id)
    await take(claim_id, terraform_version=terraform_version)
    return claim_id


async def take(claim_id: int, *, terraform_version: str) -> None:
    """Write the claimed lock object create-only, recording the result on the claim.

    The write and its record run as one tracked storage change, so a timeout or cancellation stops only
    the wait: the claim stays unresolved until the write ends, then any lock it took is released and the
    operation's held outcome resumes. Raises StateLocked when another writer holds the lock (nothing of
    theirs is touched) and LockNotTaken when taking it could not be confirmed.
    """
    from app.adapters.storage import workers
    from app.models.terraform_lock_claim import TerraformLockClaim

    async with _session_factory()() as session:
        row = await session.get(TerraformLockClaim, claim_id)
        if row is None or row.status != "preparing":
            raise ValueError(f"Claim {claim_id} is not waiting to take its lock")
        target = target_of(row)
        lock_id, operation_id, run_id, command = row.lock_id, row.operation_id, row.run_id, row.command
        runner = dict(row.runner or {})
        row.status = "claiming"
        await session.commit()

    store = state_store()
    uri = store.build_uri(target.bucket, target.lock_key)
    who = f"bioaf@{runner.get('container_id') or 'unknown'}"
    info = f"bioAF operation {operation_id} run {run_id} ({command})"
    payload = lock_payload(
        target, lock_id, command=command, info=info, who=who, version=terraform_version, created=_now()
    )
    state = {"abandoned": False, "done": False}
    # Orders "the acquirer stopped waiting" against "the write recorded its result": whichever comes second
    # finishes the job (releases a lock nothing will run under, resumes the operation it held).
    gate = asyncio.Lock()

    async def write() -> Outcome | LockObservation | None:
        """None: the lock is held. LockObservation: another writer's lock (claim settled). Outcome: the
        write's result could not be confirmed, and the claim was reconciled from the lock key."""
        from app.adapters.models import DestinationExists

        try:
            await store.write_bytes_create_only(uri, payload, content_type="application/json")
        except DestinationExists:
            # A retried write whose first attempt applied also answers "exists": read whose lock it is.
            seen = await observe(target)
            if seen.state is LockState.VALID and seen.lock_id != lock_id:
                await _record(claim_id, status="settled", outcome=Outcome.NOT_ACQUIRED.value, settled_at=_now())
                return seen
            if seen.state is not LockState.VALID:
                return await settle(claim_id, exit_proof="not_started", acquisition=True)
        except Exception as exc:  # noqa: BLE001 - the write ended without a confirmed result
            logger.warning("Taking the Terraform lock %s failed (error_type=%s)", target.reference, type(exc).__name__)
            return await settle(claim_id, exit_proof="not_started", acquisition=True)
        await _record(claim_id, status="held")
        return None

    async def write_and_finish() -> Outcome | LockObservation | None:
        try:
            result = await write()
            async with gate:
                state["done"] = True
                if not state["abandoned"]:
                    return result
            # Nobody waits for this result: nothing ran under the claim.
            await _finish_abandoned(claim_id, operation_id, acquisition=True)
            return result
        finally:
            _acquiring.discard(claim_id)

    _acquiring.add(claim_id)
    try:
        result = await asyncio.wait_for(workers.track("terraform lock write", write_and_finish()), CALL_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        import anyio

        with anyio.CancelScope(shield=True):
            async with gate:
                state["abandoned"] = True
                finished = state["done"]
            if finished:
                # The write ended just before the wait stopped; its result is recorded but unused.
                await _finish_abandoned(claim_id, None, acquisition=True)
        logger.warning(
            "Taking the Terraform lock %s did not finish in time; it is settled when it ends", target.reference
        )
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise LockNotTaken(
            f"bioAF could not confirm taking the {target.module} Terraform state lock in time, so nothing was run. "
            "bioAF settles the lock when the storage request ends."
        ) from None
    if isinstance(result, LockObservation):
        raise StateLocked(_blocker_message(target, result))
    if isinstance(result, Outcome):
        raise LockNotTaken(
            f"bioAF could not confirm taking the {target.module} Terraform state lock, so nothing was run."
            + ("" if result.completed else " The lock needs recovery before the next run.")
        )


async def _finish_abandoned(claim_id: int, operation_id: int | None, *, acquisition: bool) -> None:
    """Release a lock nothing ran under, then resume the outcome its operation held for it."""
    if await _claim_status(claim_id) != "settled":
        await settle(claim_id, exit_proof="not_started", acquisition=acquisition)
    if operation_id is not None:
        from app.services.infrastructure_operations import settle_if_locks_released

        await settle_if_locks_released(operation_id)


async def settle(claim_id: int, *, exit_proof: str | None, acquisition: bool = False) -> Outcome:
    """Resolve one claim: release its lock when both proofs hold, or record why it cannot be.

    ``exit_proof`` names what established that every Terraform child under the claim exited (see
    EXIT_PROOFS); None when nothing has. A claim whose lock write still runs in this process answers BUSY
    (``acquisition`` is that write's own reconciliation). Competing calls are serialized on the claim row: a second one
    returns BUSY without reading or changing anything. A settled claim returns its recorded outcome.
    """
    from app.models.terraform_lock_claim import TerraformLockClaim

    if exit_proof is not None and exit_proof not in EXIT_PROOFS:
        raise ValueError(f"Unknown exit proof {exit_proof!r}")
    if claim_id in _acquiring and not acquisition:
        # Its lock write is still running and may yet create the lock: only that write settles it.
        return Outcome.BUSY
    async with _session_factory()() as session:
        try:
            claim = (
                await session.execute(
                    select(TerraformLockClaim).where(TerraformLockClaim.id == claim_id).with_for_update(nowait=True)
                )
            ).scalar_one()
        except DBAPIError:
            await session.rollback()
            return Outcome.BUSY
        if claim.status == "settled":
            return Outcome(claim.outcome)
        if exit_proof is not None:
            claim.exit_proof = exit_proof
        outcome = await _resolve(claim, exit_proof=claim.exit_proof)
        claim.outcome = outcome.value
        if outcome.completed:
            claim.status = "settled"
            claim.settled_at = _now()
        await session.commit()
    logger.info("Terraform lock claim %s: %s", claim_id, outcome.value)
    return outcome


async def _resolve(claim, *, exit_proof: str | None) -> Outcome:
    target = target_of(claim)
    if not await _target_still_configured(target):
        return Outcome.TARGET_CHANGED
    seen = await observe(target)
    early = _unowned(seen, claim.lock_id)
    if early is not None:
        return early
    if exit_proof is None:
        return Outcome.OWNED_ACTIVE
    return await _release(target, claim.lock_id, seen, operation_id=claim.operation_id)


def _unowned(seen: LockObservation, lock_id: str) -> Outcome | None:
    """The outcome when ``seen`` is not this claim's lock; None when it is."""
    if seen.state is LockState.ABSENT:
        return Outcome.NO_LOCK
    if seen.state is LockState.DENIED:
        return Outcome.INSPECTION_DENIED
    if seen.state is LockState.UNAVAILABLE:
        return Outcome.UNAVAILABLE
    if seen.state is LockState.MALFORMED:
        return Outcome.MALFORMED
    if seen.lock_id != lock_id:
        return Outcome.FOREIGN
    return None


async def release_reviewed(target: LockTarget, seen: LockObservation, *, operation_id: int | None) -> Outcome:
    """Release exactly the observed lock object an administrator reviewed, conditioned on it.

    For a lock bioAF cannot attribute to a claim (taken before this release, or not readable as a
    Terraform lock): the administrator's review of that exact object is the ownership proof.
    """
    if seen.state not in (LockState.VALID, LockState.MALFORMED) or seen.condition is None:
        raise ValueError("Only an observed lock object can be released")
    return await _release(target, seen.lock_id or "", seen, operation_id=operation_id)


async def _release(target: LockTarget, lock_id: str, seen: LockObservation, *, operation_id: int | None) -> Outcome:
    from app.adapters.models import ObjectChanged, StorageAccessDenied

    if seen.condition is None:
        raise ValueError("A release needs the observed object's condition")
    store = state_store()
    uri = store.build_uri(target.bucket, target.lock_key)
    try:
        with _acting_for(operation_id):
            deleted = await asyncio.wait_for(store.delete_current(uri, seen.condition), CALL_TIMEOUT_SECONDS)
    except StorageAccessDenied:
        return Outcome.RELEASE_DENIED
    except ObjectChanged:
        # Another object is current: nothing was deleted. Read what is there now.
        return await _read_back(target, lock_id, gone=Outcome.NO_LOCK, still_ours=Outcome.CHANGED)
    except Exception as exc:  # noqa: BLE001 - lost reply, timeout, provider error: the effect is unknown
        logger.warning(
            "Releasing the Terraform lock %s: outcome unknown (error_type=%s)", target.reference, type(exc).__name__
        )
        return await _read_back(target, lock_id, gone=Outcome.RELEASED, still_ours=Outcome.UNCERTAIN)
    if not deleted:
        return Outcome.NO_LOCK
    return await _read_back(target, lock_id, gone=Outcome.RELEASED, still_ours=Outcome.UNCERTAIN)


async def _read_back(target: LockTarget, lock_id: str, *, gone: Outcome, still_ours: Outcome) -> Outcome:
    """After a release attempt, read the lock again: absent or another writer's lock settles the claim;
    this claim's lock still there, or a lock that cannot be read, does not."""
    for _ in range(READBACK_ATTEMPTS):
        seen = await observe(target)
        if seen.state is LockState.ABSENT:
            return gone
        if seen.state is LockState.VALID:
            return Outcome.FOREIGN if seen.lock_id != lock_id else still_ours
    return Outcome.UNCERTAIN


async def _target_still_configured(target: LockTarget) -> bool:
    """The claim's backend is still exactly the installation's configured one for its module."""
    from app.services.terraform_cloud import get_terraform_cloud
    from app.platform.cloud_provider import get_cloud_provider
    from app.platform.platform_config_service import PlatformConfigService

    async with _session_factory()() as session:
        provider = await get_cloud_provider(session)
        cloud = get_terraform_cloud(provider)
        config = cloud.postprocess_config(await PlatformConfigService.get_many(session, cloud.config_keys()))
    try:
        return cloud.lock_target(config, target.module).same_backend(target)
    except LockTargetUnavailable:
        return False


class _acting_for:
    """Attribute provider calls made here to ``operation_id`` (storage worker tracking)."""

    def __init__(self, operation_id: int | None):
        self.operation_id = operation_id

    def __enter__(self):
        from app.services.infrastructure_operations import _current

        self._token = _current.set(self.operation_id) if self.operation_id is not None else None
        return self

    def __exit__(self, *exc):
        if self._token is not None:
            from app.services.infrastructure_operations import _reset

            _reset(self._token)
        return False


async def unsettled_claims(session, *, operation_id: int | None = None, run_id: int | None = None) -> list:
    """Claims not yet settled, for one operation or one run."""
    from app.models.terraform_lock_claim import TerraformLockClaim

    query = select(TerraformLockClaim).where(TerraformLockClaim.status != "settled")
    if operation_id is not None:
        query = query.where(TerraformLockClaim.operation_id == operation_id)
    if run_id is not None:
        query = query.where(TerraformLockClaim.run_id == run_id)
    return list((await session.execute(query.order_by(TerraformLockClaim.id))).scalars())
