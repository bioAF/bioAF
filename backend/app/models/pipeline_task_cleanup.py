"""A cancelled or failed Pipeline Run's pending removal of its leftover task pods.

Private reconciliation state: never part of a run's API response or provenance. It is its own row
rather than part of ``pipeline_runs.provider_metadata`` so that a writer holding an older copy of the
run (a monitor pass that loaded it before a cancellation committed) cannot erase it.
"""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, false, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PipelineTaskCleanup(Base):
    __tablename__ = "pipeline_task_cleanups"

    run_id: Mapped[int] = mapped_column(Integer, ForeignKey("pipeline_runs.id", ondelete="CASCADE"), primary_key=True)
    # pending -> done | abandoned
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    # The run's Job must be stopped (cancellation, unschedulable failure): a later pass that finds it
    # still running stops it again under the run's recorded identity.
    stop_job: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("state IN ('pending', 'done', 'abandoned')", name="ck_pipeline_task_cleanups_state"),
        Index("ix_pipeline_task_cleanups_due", "state", "last_attempt_at"),
    )
