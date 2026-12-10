"""Portal state in maintenance-only object storage (dec-sec step 00).

``Blobs`` is the provider's object store with conditional writes: GCS generation preconditions
(``ifGenerationMatch``; 0 means "must not exist") or S3 conditional puts (``If-None-Match: *`` /
``If-Match: <etag>``). ``ObjectStore`` implements the portal's state on top of it, and every write it makes is
conditional on what was read:

- An operation is admitted by one create-only claim of ``active.json``; two simultaneous starts cannot both win.
- Operation records are saved with the generation they were loaded at; a stale save raises
  ``PreconditionFailed`` instead of overwriting a newer record.
- Agent results (acks), recovery points and nonces are create-only objects of their own, so an agent's
  acknowledgement never rewrites the operation record the coordinator is advancing.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable
from typing import Protocol

# needs_attention is terminal for the coordinator but stays open: only Resume or Restore moves it on.
TERMINAL = ("completed", "refused", "needs_attention", "restored", "restored_over")
ACTIVE = "active.json"
RETRIES = 8


class PreconditionFailed(Exception):
    """A conditional write lost to a concurrent writer (or the object already exists)."""


class Busy(Exception):
    """Another operation is open, or the record kept changing under us."""


def is_open(record: dict | None, now: datetime.datetime | None = None) -> bool:
    """Whether a record holds the Installation. A retention claim holds it only until it expires, so a
    cleanup that died never blocks maintenance for long."""
    if not record:
        return False
    if record.get("kind") == "retention":
        expires = record.get("expires_at")
        current = now or datetime.datetime.now(datetime.timezone.utc)
        return record["state"] == "retaining" and bool(expires) and datetime.datetime.fromisoformat(expires) > current
    return record["state"] not in TERMINAL or record["state"] == "needs_attention"


class Blobs(Protocol):
    def get(self, name: str) -> tuple[bytes | None, int]: ...
    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> int: ...
    def list(self, prefix: str) -> list[str]: ...
    def delete(self, name: str) -> None: ...


class MemoryBlobs:
    def __init__(self) -> None:
        self._data: dict[str, tuple[bytes, int]] = {}

    def get(self, name: str) -> tuple[bytes | None, int]:
        data = self._data.get(name)
        return (data[0], data[1]) if data else (None, 0)

    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> int:
        current = self._data.get(name, (b"", 0))[1]
        if if_generation is not None and if_generation != current:
            raise PreconditionFailed(name)
        self._data[name] = (data, current + 1)
        return current + 1

    def list(self, prefix: str) -> list[str]:
        return sorted(n for n in self._data if n.startswith(prefix))

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


def _encode(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True).encode()


class ObjectStore:
    def __init__(self, blobs: Blobs, now: Callable[[], datetime.datetime] | None = None) -> None:
        self.blobs = blobs
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))

    def _get(self, name: str) -> dict | None:
        data, _ = self.blobs.get(name)
        return json.loads(data) if data else None

    def _load(self, name: str) -> tuple[dict | None, int]:
        data, generation = self.blobs.get(name)
        return (json.loads(data) if data else None), generation

    def _create(self, name: str, record: dict) -> bool:
        try:
            self.blobs.put(name, _encode(record), if_generation=0)
        except PreconditionFailed:
            return False
        return True

    # -- Installation ------------------------------------------------------------------------------------

    def get_installation(self) -> dict | None:
        return self._get("installation.json")

    def create_installation(self, record: dict) -> bool:
        return self._create("installation.json", record)

    def update_installation(self, change: Callable[[dict], object]) -> dict:
        """Apply ``change`` to the current record and save it conditionally, again on a concurrent change."""
        for _ in range(RETRIES):
            record, generation = self._load("installation.json")
            if record is None:
                raise LookupError("installation")
            change(record)
            try:
                self.blobs.put("installation.json", _encode(record), if_generation=generation)
            except PreconditionFailed:
                continue
            return record
        raise Busy("installation")

    # -- Operations --------------------------------------------------------------------------------------

    def get_operation(self, operation_id: str) -> dict | None:
        return self._get(f"operations/{operation_id}.json")

    def load_operation(self, operation_id: str) -> tuple[dict | None, int]:
        return self._load(f"operations/{operation_id}.json")

    def save_operation(self, record: dict, generation: int) -> int:
        return self.blobs.put(f"operations/{record['id']}.json", _encode(record), if_generation=generation)

    def admit_operation(self, record: dict, *, replacing: str | None = None) -> int:
        """Claim the Installation for this new operation; raises Busy if another operation is open.

        ``replacing`` names the open operation this one may take over (Restore over one that needs attention).
        Returns the new operation record's generation.
        """
        pointer, pointer_generation = self._load(ACTIVE)
        if pointer:
            current = self.get_operation(pointer["operation_id"])
            if is_open(current, self.now()) and pointer["operation_id"] != replacing:
                raise Busy(pointer["operation_id"])
        name = f"operations/{record['id']}.json"
        generation = self.blobs.put(name, _encode(record), if_generation=0)
        try:
            self.blobs.put(ACTIVE, _encode({"operation_id": record["id"]}), if_generation=pointer_generation)
        except PreconditionFailed:
            self.blobs.delete(name)  # never visible: the pointer is what makes an operation open
            raise Busy("another operation was admitted first") from None
        return generation

    def reactivate(self, operation_id: str, *, replacing: str) -> None:
        """Point the Installation back at ``operation_id`` if ``replacing`` still holds it."""
        pointer, generation = self._load(ACTIVE)
        if not pointer or pointer["operation_id"] != replacing:
            raise Busy("the active operation changed")
        self.blobs.put(ACTIVE, _encode({"operation_id": operation_id}), if_generation=generation)

    def holds(self, operation_id: str) -> bool:
        """Whether the Installation is still claimed by this operation (and not taken over since)."""
        pointer = self._get(ACTIVE)
        return bool(pointer) and pointer.get("operation_id") == operation_id

    def open_operation(self) -> dict | None:
        pointer = self._get(ACTIVE)
        if not pointer:
            return None
        record = self.get_operation(pointer["operation_id"])
        return record if is_open(record, self.now()) else None

    # -- Agent results -----------------------------------------------------------------------------------

    def add_ack(self, command_id: str, ack: dict) -> bool:
        return self._create(f"acks/{command_id}.json", ack)

    def get_ack(self, command_id: str) -> dict | None:
        return self._get(f"acks/{command_id}.json")

    # -- Recovery points ---------------------------------------------------------------------------------

    def list_recovery_points(self) -> list[dict]:
        points = [self._get(n) for n in self.blobs.list("recovery-points/")]
        return sorted((p for p in points if p), key=lambda p: p["created_at"])

    def get_recovery_point(self, point_id: str) -> dict | None:
        return self._get(f"recovery-points/{point_id}.json")

    def add_recovery_point(self, record: dict) -> bool:
        return self._create(f"recovery-points/{record['id']}.json", record)

    def update_recovery_point(self, point_id: str, change: Callable[[dict], object]) -> dict:
        name = f"recovery-points/{point_id}.json"
        for _ in range(RETRIES):
            record, generation = self._load(name)
            if record is None:
                raise LookupError(point_id)
            change(record)
            try:
                self.blobs.put(name, _encode(record), if_generation=generation)
            except PreconditionFailed:
                continue
            return record
        raise Busy(point_id)

    def delete_recovery_point(self, point_id: str) -> None:
        self.blobs.delete(f"recovery-points/{point_id}.json")

    # -- Replay protection -------------------------------------------------------------------------------

    def use_nonce(self, nonce: str, expires: datetime.datetime) -> bool:
        return self._create(f"nonces/{nonce}", {"expires": expires.isoformat()})
