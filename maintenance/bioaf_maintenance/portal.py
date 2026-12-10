"""The maintenance portal's provider-neutral handlers (dec-sec step 00).

Hosted outside the application VM (Cloud Run behind IAP on GCP; API Gateway and Lambda behind Cognito on
AWS). The hosting adapter authenticates people with the platform's sign-in and passes the verified email;
this module authorizes it against the Installation's registered recovery administrators. A bioAF
application token is never an input here.

Agents sign each request (method, path, body hash, timestamp, nonce, Installation) with the Ed25519 key
they registered; registration itself must also carry the provider's instance identity for this
Installation's VM. Commands are signed with the portal's key so the agent can verify them.

Concurrency: agent requests, coordinator ticks and administrator requests run independently. Admission is
one create-only claim; agent results are their own create-only objects; the coordinator holds a lease on
the operation while it acts and saves the operation (conditionally) before each cloud action, so an action
is never taken without a durable record of it and two ticks never act at once.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import re
import secrets
from collections.abc import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from bioaf_maintenance import operation as op_mod
from bioaf_maintenance.objectstore import Busy, PreconditionFailed
from bioaf_maintenance.store import Store

MAX_SKEW = datetime.timedelta(minutes=5)
MAX_BODY = 64 * 1024
MAX_OUTPUT = 4096
BOOT_ID = re.compile(r"[0-9a-f-]{8,64}")
VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}")
COMMAND_ID = re.compile(r"[0-9a-f]{32}")
# Longer than one tick can take (a Compute Engine operation is waited for up to 15 minutes); renewed at
# each save, so a tick that died is taken over once its lease runs out.
LEASE = datetime.timedelta(minutes=20)
# Ticks come every 30 seconds while a coordinator runs. An open operation with no tick for this long, and no
# live lease, has lost its coordinator (cancelled, timed out, or ended without reporting): it is stranded,
# and the administrator may resume it in place or restore over it.
STRANDED_AFTER = datetime.timedelta(minutes=10)
# A retention pass holds the Installation for RETENTION_CLAIM and acts only within RETENTION_WORK_LIMIT of
# its start, checking before each deletion that it still holds the claim. The hosting platform ends the
# request at the work limit (Lambda and Cloud Run timeouts), so a stalled worker cannot act after its claim
# lapses and another operation takes over.
RETENTION_WORK_LIMIT = datetime.timedelta(minutes=5)
RETENTION_CLAIM = datetime.timedelta(minutes=15)


class Unauthorized(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Portal:
    def __init__(
        self,
        *,
        store: Store,
        installation_id: str,
        instance_id: str,
        signing_key: Ed25519PrivateKey,
        provider: op_mod.Provider,
        bundles: op_mod.Bundles,
        verify_instance_identity: Callable[[str], str | None],
        now: Callable[[], datetime.datetime],
        start_coordinator: Callable[[str, int], None],
        recovery_public_key: Callable[[], str] = lambda: "",
    ) -> None:
        self.start_coordinator = start_coordinator
        self.recovery_public_key = recovery_public_key
        self.store = store
        self.installation_id = installation_id
        self.instance_id = instance_id
        self.signing_key = signing_key
        self.context = op_mod.Context(provider=provider, bundles=bundles, now=now)
        self.verify_instance_identity = verify_instance_identity
        self.now = now

    # -- Agents --------------------------------------------------------------------------------------

    def public_keys(self) -> dict:
        """The public halves an agent pins at enrollment: the command-signing key and the recovery key."""
        return {
            "portal_public_key": self.signing_key.public_key()
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            .decode(),
            "recovery_public_key": self.recovery_public_key(),
        }

    def _authenticate(self, path: str, headers: dict, raw: bytes, public_key_pem: str | None) -> dict:
        h = {k.lower(): v for k, v in headers.items()}
        if len(raw) > MAX_BODY or h.get("x-bioaf-installation") != self.installation_id:
            raise Unauthorized("installation")
        try:
            stamp = datetime.datetime.fromisoformat(h["x-bioaf-timestamp"])
            signature = base64.b64decode(h["x-bioaf-signature"], validate=True)
            nonce = h["x-bioaf-nonce"]
        except (KeyError, ValueError, TypeError):
            raise Unauthorized("headers") from None
        if stamp.tzinfo is None or abs(self.now() - stamp) > MAX_SKEW:
            raise Unauthorized("timestamp")
        if not public_key_pem:
            raise Unauthorized("unregistered")
        canonical = "\n".join(
            ["POST", path, hashlib.sha256(raw).hexdigest(), h["x-bioaf-timestamp"], nonce, self.installation_id]
        ).encode()
        key = serialization.load_pem_public_key(public_key_pem.encode())
        if not isinstance(key, Ed25519PublicKey):
            raise Unauthorized("key type")
        try:
            key.verify(signature, canonical)
        except InvalidSignature:
            raise Unauthorized("signature") from None
        if not re.fullmatch(r"[0-9a-f]{16,64}|[A-Za-z0-9_-]{1,64}", nonce) or not self.store.use_nonce(
            nonce, stamp + MAX_SKEW
        ):
            raise Unauthorized("nonce")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise Unauthorized("body") from None
        if not isinstance(body, dict):
            raise Unauthorized("body")
        return body

    def agent_register(self, headers: dict, raw: bytes) -> dict:
        installation = self._installation()
        h = {k.lower(): v for k, v in headers.items()}
        if self.verify_instance_identity(h.get("x-bioaf-instance-identity", "")) != self.instance_id:
            raise Unauthorized("instance identity")
        try:
            offered = json.loads(raw)["public_key"]
        except (ValueError, KeyError, TypeError):
            raise Unauthorized("body") from None
        registered = installation.get("agent_public_key")
        if registered and registered != offered:
            raise Unauthorized("another agent key is registered")
        self._authenticate("/agent/register", headers, raw, offered)

        def enroll(record: dict) -> None:
            if record.get("agent_public_key") not in (None, offered):
                raise Unauthorized("another agent key is registered")
            record["agent_public_key"] = offered
            record["enrollment"] = "enrolled"

        self.store.update_installation(enroll)
        return {"registered": True}

    def agent_poll(self, headers: dict, raw: bytes) -> dict:
        installation = self._installation()
        body = self._authenticate("/agent/poll", headers, raw, installation.get("agent_public_key"))
        boot = body.get("boot_id")

        def seen(record: dict) -> None:
            # The coordinator reads the boot ID from here; the operation record is the coordinator's alone.
            record["agent_last_seen"] = self.now().isoformat()
            if isinstance(boot, str) and BOOT_ID.fullmatch(boot):
                record["agent_boot_id"] = boot

        self.store.update_installation(seen)
        record = self._open_maintenance()
        if record is None:
            return {}
        pending = op_mod.Operation.from_dict(record).pending
        if pending is None or not pending.command_id or self.store.get_ack(pending.command_id) is not None:
            return {}
        if datetime.datetime.fromisoformat(pending.expires_at) <= self.now():
            return {}
        command = {
            "name": pending.name,
            "operation_id": pending.operation_id,
            "command_id": pending.command_id,
            "sequence": pending.sequence,
            "expires_at": pending.expires_at,
            "installation_id": self.installation_id,
            "args": pending.args,
        }
        canonical = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
        return {"command": command, "signature": base64.b64encode(self.signing_key.sign(canonical)).decode()}

    def agent_ack(self, headers: dict, raw: bytes) -> dict:
        installation = self._installation()
        body = self._authenticate("/agent/ack", headers, raw, installation.get("agent_public_key"))
        record = self._open_maintenance()
        command_id = body.get("command_id")
        if record is None or not isinstance(command_id, str) or not COMMAND_ID.fullmatch(command_id):
            return {"accepted": False}
        pending = record.get("pending")
        if (
            not pending
            or command_id != pending.get("command_id")
            or body.get("name") != pending["name"]
            or body.get("operation_id") != pending["operation_id"]
        ):
            return {"accepted": False}
        exit_code = body.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            return {"accepted": False}
        output = body.get("output") if isinstance(body.get("output"), str) else ""
        phase = body.get("phase") if isinstance(body.get("phase"), str) else None
        # Create-only and separate from the operation record: the first result for a command is the result.
        self.store.add_ack(
            command_id,
            {"command_id": command_id, "exit_code": exit_code, "output": output[:MAX_OUTPUT], "phase": phase},
        )
        return {"accepted": True}

    # -- Coordinator ---------------------------------------------------------------------------------

    def tick(self, operation_id: str, attempt: int | None = None) -> dict:
        """Called by the coordinator's loop: advance one operation and report whether it is finished.

        A tick from an execution other than the operation's current attempt stops that execution. A tick
        while another holds the lease does nothing. Otherwise the tick takes the lease, saves the operation
        before each cloud action (``Context.checkpoint``) and at the end, each save conditional on the last.
        """
        record, generation = self.store.load_operation(operation_id)
        if record is None or record.get("kind") == "retention":
            raise NotFound(operation_id)
        if attempt is not None and attempt != record.get("coordinator_attempt", 0):
            return {"state": record["state"], "done": True, "superseded": True}
        if record["state"] in op_mod.TERMINAL or record.get("coordinator_stopped"):
            return {"state": record["state"], "done": True}
        now = self.now()
        lease_until = record.get("lease_until")
        if lease_until and datetime.datetime.fromisoformat(lease_until) > now:
            return {"state": record["state"], "done": False, "busy": True}
        owner = secrets.token_hex(8)
        op = op_mod.Operation.from_dict(record)
        op.lease_owner, op.lease_until = owner, (now + LEASE).isoformat()
        saved: dict = {"generation": generation, "record": None}

        def save(current: op_mod.Operation) -> None:
            current.lease_owner, current.lease_until = owner, (self.now() + LEASE).isoformat()
            current.last_tick_at = self.now().isoformat()
            data = current.to_dict()
            saved["generation"] = self.store.save_operation(data, saved["generation"])
            saved["record"] = data

        try:
            save(op)
        except PreconditionFailed:
            return {"state": record["state"], "done": False, "busy": True}
        installation = self.store.get_installation() or {}
        if installation.get("agent_boot_id"):
            op.agent_boot_id = installation["agent_boot_id"]
        if op.pending is not None and op.pending.command_id:
            answer = self.store.get_ack(op.pending.command_id)
            op.ack = op_mod.Ack(**answer) if answer else op.ack
        context = op_mod.Context(
            provider=self.context.provider, bundles=self.context.bundles, now=self.now, checkpoint=save
        )
        try:
            op_mod.advance(op, context)
        except PreconditionFailed:
            # Someone else changed the operation; nothing was done after our last save. The next tick goes on.
            return {"state": record["state"], "done": False, "busy": True}
        except Exception:
            # A cloud or storage failure part-way: keep exactly what was last saved and release the lease, so
            # the coordinator's retry continues from the durable record instead of waiting the lease out.
            last = dict(saved["record"], lease_owner=None, lease_until=None)
            try:
                self.store.save_operation(last, saved["generation"])
            except PreconditionFailed:
                pass
            raise
        for point in op.recovery_points:
            self.store.add_recovery_point(point)
        op.lease_owner, op.lease_until = None, None
        op.last_tick_at = self.now().isoformat()
        self.store.save_operation(op.to_dict(), saved["generation"])
        return {"state": op.state, "done": op.state in op_mod.TERMINAL}

    def coordinator_failed(self, operation_id: str, attempt: int | None = None) -> dict:
        """The coordinator execution is ending without finishing (retries exhausted or its bound reached).
        The operation keeps its state and is marked as having no coordinator, so the administrator can
        Resume it in place or Restore over it. A report from a superseded execution changes nothing."""
        record, generation = self.store.load_operation(operation_id)
        if record is None or record.get("kind") == "retention":
            raise NotFound(operation_id)
        current = attempt is None or attempt == record.get("coordinator_attempt", 0)
        if current and record["state"] not in op_mod.TERMINAL:
            record["coordinator_stopped"] = True
            record["lease_owner"], record["lease_until"] = None, None
            try:
                self.store.save_operation(record, generation)
            except PreconditionFailed:
                pass  # changed meanwhile (a Resume, or a tick still finishing): that state stands
        return {"state": record["state"], "done": True}

    def _open_maintenance(self) -> dict | None:
        """The open maintenance operation, if any (a retention pass's claim is not one)."""
        record = self.store.open_operation()
        return None if record is None or record.get("kind") == "retention" else record

    def _stranded(self, record: dict) -> bool:
        """An open operation no coordinator is advancing."""
        if record.get("kind") == "retention" or record["state"] in op_mod.TERMINAL:
            return False
        if record.get("coordinator_stopped"):
            return True
        now = self.now()
        lease_until = record.get("lease_until")
        if lease_until and datetime.datetime.fromisoformat(lease_until) > now:
            return False
        last = record.get("last_tick_at") or record.get("created_at")
        return bool(last) and now - datetime.datetime.fromisoformat(last) > STRANDED_AFTER

    def cleanup(self) -> dict:
        """Daily retention pass (its own, narrower identity in deployment): delete only eligible points."""
        return Retention(store=self.store, provider=self.context.provider, now=self.now).cleanup()

    # -- Administrators ------------------------------------------------------------------------------

    def _installation(self) -> dict:
        installation = self.store.get_installation()
        if installation is None:
            raise Conflict("not enrolled")
        return installation

    def _admin(self, email: str | None) -> dict:
        installation = self._installation()
        if not email or email.lower() not in [a.lower() for a in installation.get("admins", [])]:
            raise Forbidden("not a recovery administrator for this Installation")
        return installation

    def status(self, email: str | None) -> dict:
        installation = self._admin(email)
        record = self.store.open_operation()
        return {
            "enrollment": installation.get("enrollment"),
            "agent_last_seen": installation.get("agent_last_seen"),
            "operation": None
            if record is None or record.get("kind") == "retention"
            else {
                **{
                    k: record.get(k)
                    for k in ("id", "kind", "target", "stage", "state", "reason", "since", "requested_by", "reached")
                },
                "coordinator_stopped": self._stranded(record),
            },
            "recovery_points": [
                {"id": p["id"], "stage": p.get("stage"), "created_at": p["created_at"]}
                for p in self.store.list_recovery_points()
                if not p.get("deleting")
            ],
        }

    def start(self, email: str, *, kind: str, target: str) -> dict:
        installation = self._admin(email)
        if installation.get("enrollment") != "enrolled":
            raise Conflict("maintenance is not set up yet")
        if kind not in ("os_upgrade", "pending_maintenance") or not VERSION.fullmatch(target):
            raise Conflict("unsupported request")
        op = op_mod.new_operation(
            f"op-{secrets.token_hex(6)}", self.installation_id, kind, target, requested_by=email, now=self.now()
        )
        op.agent_boot_id = installation.get("agent_boot_id")
        op.coordinator_attempt = 1
        try:
            admitted = self.store.admit_operation(op.to_dict())
        except Busy:
            raise Conflict("another maintenance operation is in progress") from None
        return self._launch(op, admitted)

    def _launch(self, op: op_mod.Operation, admitted: int, *, on_failure: Callable[[], None] | None = None) -> dict:
        """Start the coordinator for an admitted operation. The coordinator takes every action, after the
        record exists, and its first save (the lease) changes the record's generation.

        A failed start is uncertain: the cloud may have accepted it before the call failed. So the operation is
        closed as refused only by a write conditional on the record being exactly as admitted. If that write
        loses, the coordinator is already running and owns the operation: the start succeeded. If it wins, a
        coordinator that starts later finds the operation refused and does nothing.
        """
        try:
            self.start_coordinator(op.id, op.coordinator_attempt)
        except Exception:  # noqa: BLE001 - any provider failure, including a timeout after acceptance
            record = op.to_dict()
            record["state"], record["reason"] = "refused", "coordinator_unavailable"
            try:
                self.store.save_operation(record, admitted)
            except PreconditionFailed:
                return self.store.get_operation(op.id) or op.to_dict()
            if on_failure is not None:
                on_failure()
            raise Conflict("the maintenance coordinator could not be started; nothing was changed") from None
        return op.to_dict()

    def resume(self, email: str, operation_id: str) -> dict:
        self._admin(email)
        record, generation = self.store.load_operation(operation_id)
        if record is None or record.get("kind") == "retention":
            raise NotFound(operation_id)
        if self._stranded(record):
            # No coordinator is advancing it: start a new one where it stopped. Every state is safe to enter
            # again (each cloud action is idempotent and recorded first; host steps are matched by identity).
            op = op_mod.restart_after_stranding(op_mod.Operation.from_dict(record), self.now())
            op.coordinator_stopped = False
            op.lease_owner, op.lease_until = None, None
        else:
            try:
                op = op_mod.resume(op_mod.Operation.from_dict(record), now=self.now())
            except op_mod.NotAllowed:
                raise Conflict("this step cannot be retried; restore a recovery point instead") from None
        # Each coordinator execution is one attempt with its own name; an earlier execution stops itself.
        op.coordinator_attempt = record.get("coordinator_attempt", 0) + 1
        try:
            resumed_generation = self.store.save_operation(op.to_dict(), generation)
        except PreconditionFailed:
            raise Conflict("the operation changed; reload and try again") from None
        try:
            self.start_coordinator(op.id, op.coordinator_attempt)
        except Exception:  # noqa: BLE001 - uncertain: see _launch
            record["coordinator_attempt"] = op.coordinator_attempt
            try:
                # Back to needs attention (still resumable) only if no coordinator has touched it since.
                self.store.save_operation(record, resumed_generation)
            except PreconditionFailed:
                return self.store.get_operation(op.id) or op.to_dict()
            raise Conflict("the maintenance coordinator could not be started; try Resume again") from None
        return op.to_dict()

    def restore(self, email: str, *, point_id: str, confirm: bool) -> dict:
        installation = self._admin(email)
        point = self.store.get_recovery_point(point_id)
        if point is None or point.get("deleting"):
            raise NotFound(point_id)
        if not confirm:
            raise Conflict("confirm that bioAF's database and server settings go back to this recovery point")
        current = self.store.open_operation()
        if current is not None and current["state"] != "needs_attention" and not self._stranded(current):
            raise Conflict("another maintenance operation is in progress")
        op = op_mod.new_operation(
            f"op-{secrets.token_hex(6)}",
            self.installation_id,
            "restore",
            point.get("stage") or "26.04",
            requested_by=email,
            now=self.now(),
            restore_point=point,
        )
        op.agent_boot_id = installation.get("agent_boot_id")
        op.coordinator_attempt = 1
        replaced = current["id"] if current else None
        try:
            admitted = self.store.admit_operation(op.to_dict(), replacing=replaced)
        except Busy:
            raise Conflict("another maintenance operation is in progress") from None
        # Retention cannot run while this operation holds the Installation, but it may have deleted the point
        # between the read above and the claim: check again now that nothing else can.
        rechecked = self.store.get_recovery_point(point_id)
        if rechecked is None or rechecked.get("deleting"):
            record = op.to_dict()
            record["state"], record["reason"] = "refused", "recovery_point_gone"
            self.store.save_operation(record, admitted)
            if replaced is not None:
                self.store.reactivate(replaced, replacing=op.id)
            raise Conflict("that recovery point no longer exists; choose another")
        if replaced is None:
            return self._launch(op, admitted)
        # The operation that needs attention (or lost its coordinator) ends here; Restore takes over the host.
        stuck, generation = self.store.load_operation(replaced)
        prior_state = stuck["state"]
        stuck["state"] = "restored_over"
        stuck_generation = self.store.save_operation(stuck, generation)

        def put_back() -> None:
            stuck["state"] = prior_state
            self.store.save_operation(stuck, stuck_generation)
            self.store.reactivate(replaced, replacing=op.id)

        return self._launch(op, admitted, on_failure=put_back)


class Retention:
    """The retention pass alone: the store and the provider, nothing that signs or decrypts.

    Deployed with its own identity, which can delete snapshots but cannot read the portal's signing key.
    """

    def __init__(self, *, store: Store, provider: op_mod.Provider, now: Callable[[], datetime.datetime]) -> None:
        self.store, self.provider, self.now = store, provider, now

    def cleanup(self) -> dict:
        """Delete eligible recovery points while holding the Installation, the same create-only claim every
        maintenance operation takes. So no Restore can select a point while retention may delete it, and
        retention never runs while any operation (including one that needs attention) is open."""
        from bioaf_maintenance import retention

        now = self.now()
        claim = {
            "id": f"retention-{secrets.token_hex(6)}",
            "kind": "retention",
            "state": "retaining",
            "created_at": now.isoformat(),
            "expires_at": (now + RETENTION_CLAIM).isoformat(),
        }
        try:
            generation = self.store.admit_operation(claim)
        except Busy:
            return {"deleted": [], "skipped": "maintenance in progress"}
        deleted: list[str] = []

        def fenced() -> bool:
            # Within the work limit, and still the claim the Installation points to.
            return self.now() - now < RETENTION_WORK_LIMIT and self.store.holds(claim["id"])

        try:
            points = self.store.list_recovery_points()
            # Points whose deletion already started are finished first; the rest by the retention rules.
            unfinished = [p["id"] for p in points if p.get("deleting")]
            usable = [p for p in points if not p.get("deleting")]
            for point_id in unfinished + retention.eligible(usable, operations=[], now=now):
                if not fenced():
                    break
                # Unusable from here on: it is no longer offered or accepted for Restore, whatever happens next.
                point = self.store.update_recovery_point(point_id, lambda p: p.update(deleting=True))
                done = list(point.get("deleted_snapshots", []))
                try:
                    for disk in point.get("disks", []):
                        if disk["snapshot"] in done:
                            continue
                        if not fenced():
                            raise TimeoutError("retention stopped")
                        self.provider.delete_snapshot(disk["snapshot"])  # an absent snapshot counts as deleted
                        done.append(disk["snapshot"])
                        self.store.update_recovery_point(point_id, lambda p: p.update(deleted_snapshots=list(done)))
                except Exception:  # noqa: BLE001 - progress is saved; the next pass continues from it
                    continue
                self.store.delete_recovery_point(point_id)
                deleted.append(point_id)
        finally:
            claim["state"] = "completed"
            try:
                self.store.save_operation(claim, generation)
            except PreconditionFailed:
                pass
        return {"deleted": deleted}
