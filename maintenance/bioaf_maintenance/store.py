"""Durable portal state (dec-sec step 00): one Installation, its operations, recovery points and nonces.

Deployed adapters keep these records in maintenance-only object storage (GCS with generation
preconditions, S3 with conditional writes) so the portal and coordinator stay consistent without the
application VM. ``MemoryStore`` is the same contract in memory, for tests.
"""

from __future__ import annotations

import copy
import datetime
from typing import Protocol


class Store(Protocol):
    def get_installation(self) -> dict | None: ...
    def put_installation(self, record: dict) -> None: ...
    def get_operation(self, operation_id: str) -> dict | None: ...
    def put_operation(self, record: dict) -> None: ...
    def open_operation(self) -> dict | None: ...
    def list_recovery_points(self) -> list[dict]: ...
    def get_recovery_point(self, point_id: str) -> dict | None: ...
    def put_recovery_point(self, record: dict) -> None: ...
    def delete_recovery_point(self, point_id: str) -> None: ...
    def use_nonce(self, nonce: str, expires: datetime.datetime) -> bool: ...


TERMINAL = ("completed", "refused", "needs_attention", "restored", "restored_over")


class MemoryStore:
    def __init__(self) -> None:
        self._installation: dict | None = None
        self._operations: dict[str, dict] = {}
        self._points: dict[str, dict] = {}
        self._nonces: dict[str, datetime.datetime] = {}

    def get_installation(self) -> dict | None:
        return copy.deepcopy(self._installation)

    def put_installation(self, record: dict) -> None:
        self._installation = copy.deepcopy(record)

    def get_operation(self, operation_id: str) -> dict | None:
        return copy.deepcopy(self._operations.get(operation_id))

    def put_operation(self, record: dict) -> None:
        self._operations[record["id"]] = copy.deepcopy(record)

    def open_operation(self) -> dict | None:
        for record in self._operations.values():
            # needs_attention stays open: only Resume or Restore moves it on.
            if record["state"] not in TERMINAL or record["state"] == "needs_attention":
                return copy.deepcopy(record)
        return None

    def list_recovery_points(self) -> list[dict]:
        return [copy.deepcopy(p) for p in sorted(self._points.values(), key=lambda p: p["created_at"])]

    def get_recovery_point(self, point_id: str) -> dict | None:
        return copy.deepcopy(self._points.get(point_id))

    def put_recovery_point(self, record: dict) -> None:
        self._points[record["id"]] = copy.deepcopy(record)

    def delete_recovery_point(self, point_id: str) -> None:
        self._points.pop(point_id, None)

    def use_nonce(self, nonce: str, expires: datetime.datetime) -> bool:
        if nonce in self._nonces:
            return False
        self._nonces[nonce] = expires
        return True
