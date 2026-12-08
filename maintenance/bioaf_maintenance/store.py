"""Durable portal state (dec-sec step 00): one Installation, its operations, recovery points and nonces.

Deployed adapters keep these records in maintenance-only object storage (GCS with generation
preconditions, S3 with conditional writes); see ``objectstore``. ``MemoryStore`` is the same store over
in-memory blobs with the same conditional-write contract, for tests.
"""

from __future__ import annotations

from bioaf_maintenance.objectstore import TERMINAL, MemoryBlobs, ObjectStore

Store = ObjectStore

__all__ = ["TERMINAL", "MemoryStore", "Store"]


class MemoryStore(ObjectStore):
    def __init__(self, now=None) -> None:
        super().__init__(MemoryBlobs(), now)
