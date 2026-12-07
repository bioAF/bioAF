"""Portal state in maintenance-only object storage (dec-sec step 00).

``Blobs`` is the provider's object store with conditional writes: GCS generation preconditions
(``ifGenerationMatch``; 0 means "must not exist") or S3 conditional puts (``If-None-Match: *`` /
``If-Match: <etag>``). ``ObjectStore`` implements the portal's ``Store`` on top of it. Nonces are
create-only objects, so a replayed agent request is refused by every portal instance.
"""

from __future__ import annotations

import datetime
import json
from typing import Protocol

from bioaf_maintenance.store import TERMINAL


class PreconditionFailed(Exception):
    """A conditional write lost to a concurrent writer (or the object already exists)."""


class Blobs(Protocol):
    def get(self, name: str) -> tuple[bytes | None, int]: ...
    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> None: ...
    def list(self, prefix: str) -> list[str]: ...
    def delete(self, name: str) -> None: ...


class MemoryBlobs:
    def __init__(self) -> None:
        self._data: dict[str, tuple[bytes, int]] = {}

    def get(self, name: str) -> tuple[bytes | None, int]:
        data = self._data.get(name)
        return (data[0], data[1]) if data else (None, 0)

    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> None:
        current = self._data.get(name, (b"", 0))[1]
        if if_generation is not None and if_generation != current:
            raise PreconditionFailed(name)
        self._data[name] = (data, current + 1)

    def list(self, prefix: str) -> list[str]:
        return sorted(n for n in self._data if n.startswith(prefix))

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


class ObjectStore:
    def __init__(self, blobs: Blobs) -> None:
        self.blobs = blobs

    def _get(self, name: str) -> dict | None:
        data, _ = self.blobs.get(name)
        return json.loads(data) if data else None

    def _put(self, name: str, record: dict) -> None:
        self.blobs.put(name, json.dumps(record, sort_keys=True).encode())

    def get_installation(self) -> dict | None:
        return self._get("installation.json")

    def put_installation(self, record: dict) -> None:
        self._put("installation.json", record)

    def get_operation(self, operation_id: str) -> dict | None:
        return self._get(f"operations/{operation_id}.json")

    def put_operation(self, record: dict) -> None:
        self._put(f"operations/{record['id']}.json", record)

    def open_operation(self) -> dict | None:
        for name in self.blobs.list("operations/"):
            record = self._get(name)
            if record and (record["state"] not in TERMINAL or record["state"] == "needs_attention"):
                return record
        return None

    def list_recovery_points(self) -> list[dict]:
        points = [self._get(n) for n in self.blobs.list("recovery-points/")]
        return sorted((p for p in points if p), key=lambda p: p["created_at"])

    def get_recovery_point(self, point_id: str) -> dict | None:
        return self._get(f"recovery-points/{point_id}.json")

    def put_recovery_point(self, record: dict) -> None:
        self._put(f"recovery-points/{record['id']}.json", record)

    def delete_recovery_point(self, point_id: str) -> None:
        self.blobs.delete(f"recovery-points/{point_id}.json")

    def use_nonce(self, nonce: str, expires: datetime.datetime) -> bool:
        try:
            self.blobs.put(f"nonces/{nonce}", expires.isoformat().encode(), if_generation=0)
        except PreconditionFailed:
            return False
        return True
