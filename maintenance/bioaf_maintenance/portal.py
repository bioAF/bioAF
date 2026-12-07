"""The maintenance portal's provider-neutral handlers (dec-sec step 00).

Hosted outside the application VM (Cloud Run behind IAP on GCP; API Gateway and Lambda behind Cognito on
AWS). The hosting adapter authenticates people with the platform's sign-in and passes the verified email;
this module authorizes it against the Installation's registered recovery administrators. A bioAF
application token is never an input here.

Agents sign each request (method, path, body hash, timestamp, nonce, Installation) with the Ed25519 key
they registered; registration itself must also carry the provider's instance identity for this
Installation's VM. Commands are signed with the portal's key so the agent can verify them.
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
from bioaf_maintenance.store import Store

MAX_SKEW = datetime.timedelta(minutes=5)
MAX_BODY = 64 * 1024
MAX_OUTPUT = 4096
BOOT_ID = re.compile(r"[0-9a-f-]{8,64}")
VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}")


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
        start_coordinator: Callable[[str], None],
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
        installation["agent_public_key"] = offered
        installation["enrollment"] = "enrolled"
        self.store.put_installation(installation)
        return {"registered": True}

    def agent_poll(self, headers: dict, raw: bytes) -> dict:
        installation = self._installation()
        body = self._authenticate("/agent/poll", headers, raw, installation.get("agent_public_key"))
        installation["agent_last_seen"] = self.now().isoformat()
        boot = body.get("boot_id")
        if isinstance(boot, str) and BOOT_ID.fullmatch(boot):
            installation["agent_boot_id"] = boot
        self.store.put_installation(installation)
        record = self.store.open_operation()
        if record is None:
            return {}
        if isinstance(boot, str) and BOOT_ID.fullmatch(boot):
            record["agent_boot_id"] = boot
            self.store.put_operation(record)
        op = op_mod.Operation.from_dict(record)
        pending = op.pending
        if pending is None or (op.ack is not None and op.ack.sequence == pending.sequence):
            return {}
        if datetime.datetime.fromisoformat(pending.expires_at) <= self.now():
            return {}
        command = {
            "name": pending.name,
            "operation_id": pending.operation_id,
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
        record = self.store.open_operation()
        if record is None or not isinstance(body.get("sequence"), int):
            return {"accepted": False}
        pending = record.get("pending")
        if not pending or body["sequence"] != pending["sequence"] or body.get("name") != pending["name"]:
            return {"accepted": False}
        exit_code = body.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            return {"accepted": False}
        output = body.get("output") if isinstance(body.get("output"), str) else ""
        phase = body.get("phase") if isinstance(body.get("phase"), str) else None
        record["ack"] = {
            "sequence": body["sequence"],
            "exit_code": exit_code,
            "output": output[:MAX_OUTPUT],
            "phase": phase,
        }
        self.store.put_operation(record)
        return {"accepted": True}

    # -- Coordinator ---------------------------------------------------------------------------------

    def tick(self, operation_id: str) -> dict:
        """Called by the coordinator's loop: advance one operation and report whether it is finished."""
        record = self.store.get_operation(operation_id)
        if record is None:
            raise NotFound(operation_id)
        op = op_mod.advance(op_mod.Operation.from_dict(record), self.context)
        for point in op.recovery_points:
            if self.store.get_recovery_point(point["id"]) is None:
                self.store.put_recovery_point(point)
        self.store.put_operation(op.to_dict())
        return {"state": op.state, "done": op.state in op_mod.TERMINAL}

    def cleanup(self) -> dict:
        """Daily retention pass (its own, narrower identity in deployment): delete only eligible points."""
        from bioaf_maintenance import retention

        operations = [o for o in [self.store.open_operation()] if o]
        eligible = retention.eligible(self.store.list_recovery_points(), operations=operations, now=self.now())
        deleted = []
        for point_id in eligible:
            point = self.store.get_recovery_point(point_id)
            try:
                for disk in (point or {}).get("disks", []):
                    self.context.provider.delete_snapshot(disk["snapshot"])
            except Exception:  # noqa: BLE001 - keep the record; the next pass retries
                continue
            self.store.delete_recovery_point(point_id)
            deleted.append(point_id)
        return {"deleted": deleted}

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
            if record is None
            else {
                k: record.get(k) for k in ("id", "kind", "target", "stage", "state", "reason", "since", "requested_by")
            },
            "recovery_points": [
                {"id": p["id"], "stage": p.get("stage"), "created_at": p["created_at"]}
                for p in self.store.list_recovery_points()
            ],
        }

    def start(self, email: str, *, kind: str, target: str) -> dict:
        installation = self._admin(email)
        if installation.get("enrollment") != "enrolled":
            raise Conflict("maintenance is not set up yet")
        if kind not in ("os_upgrade", "pending_maintenance") or not VERSION.fullmatch(target):
            raise Conflict("unsupported request")
        if self.store.open_operation() is not None:
            raise Conflict("another maintenance operation is in progress")
        op = op_mod.new_operation(
            f"op-{secrets.token_hex(6)}", self.installation_id, kind, target, requested_by=email, now=self.now()
        )
        op.agent_boot_id = installation.get("agent_boot_id")
        return self._launch(op)

    def _launch(self, op: op_mod.Operation) -> dict:
        """Record the operation and start its coordinator execution; nothing stays open if that fails."""
        op_mod.advance(op, self.context)
        self.store.put_operation(op.to_dict())
        try:
            self.start_coordinator(op.id)
        except Exception:  # noqa: BLE001 - any provider failure: close the operation as refused
            op.state, op.reason, op.pending = "refused", "coordinator_unavailable", None
            self.store.put_operation(op.to_dict())
            raise Conflict("the maintenance coordinator could not be started; nothing was changed") from None
        return op.to_dict()

    def resume(self, email: str, operation_id: str) -> dict:
        self._admin(email)
        record = self.store.get_operation(operation_id)
        if record is None:
            raise NotFound(operation_id)
        try:
            op = op_mod.resume(op_mod.Operation.from_dict(record), now=self.now())
        except op_mod.NotAllowed:
            raise Conflict("this step cannot be retried; restore a recovery point instead") from None
        self.store.put_operation(op.to_dict())
        # The previous execution ended when the operation needed attention; Resume starts a new one.
        self.start_coordinator(op.id)
        return op.to_dict()

    def restore(self, email: str, *, point_id: str, confirm: bool) -> dict:
        installation = self._admin(email)
        point = self.store.get_recovery_point(point_id)
        if point is None:
            raise NotFound(point_id)
        if not confirm:
            raise Conflict("confirm that bioAF's database and server settings go back to this recovery point")
        record = self.store.open_operation()
        if record is not None and record["state"] != "needs_attention":
            raise Conflict("another maintenance operation is in progress")
        if record is not None:
            # The operation that needs attention ends here; Restore takes over the host.
            record["state"] = "restored_over"
            self.store.put_operation(record)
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
        return self._launch(op)
