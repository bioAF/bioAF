"""The compute adapter's answer to "remove this finished launch's leftover task workloads"."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class TaskCleanupOutcome(str, Enum):
    # This backend cannot clean up here (simulated compute, or no task workloads of its own). Pending
    # work is kept for a backend that can, and is never escalated.
    UNSUPPORTED = "unsupported"
    # The cluster could not be asked, or its answer did not prove anything. Retry.
    UNKNOWN = "unknown"
    # Task pods remain, or the launch's head can still create them. Retry.
    PENDING = "pending"
    # The launch's Job has ended (or is gone) and none of its task pods remain.
    CLEAR = "clear"


@dataclass(frozen=True)
class TaskCleanupResult:
    outcome: TaskCleanupOutcome
    # This launch's task pods listed (including ones already terminating or kept for evidence).
    found: int = 0
    deleted: int = 0
    failed: int = 0
    # Terminated pods not deleted because their termination was not recorded first.
    kept_for_evidence: int = 0
    # This launch's Job exists and has not ended: whoever needed it stopped must stop it again.
    # None: the Job could not be read.
    job_running: bool | None = False
    # The namespace the adapter looked in (for operator messages).
    namespace: str | None = None
