"""Pipeline task cleanups: private state for removing a finished launch's leftover task pods.

Revision ID: 160
Revises: 159
Create Date: 2026-12-16

Additive only: one new table, one row per cancelled or failed run that still needs its task pods
removed (or its failure's completion work done). Nothing is backfilled; no released version recorded
this state. The downgrade refuses while any row is unfinished or its Job may still be running.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "160"
down_revision = "159"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pipeline_task_cleanups",
        sa.Column(
            "run_id",
            sa.Integer,
            sa.ForeignKey("pipeline_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("stop_job", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_outcome", sa.String(16), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completion_pending", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("evidence", postgresql.JSONB, nullable=True),
        sa.Column("job_may_run", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("state IN ('pending', 'done', 'abandoned')", name="ck_pipeline_task_cleanups_state"),
    )
    op.create_index("ix_pipeline_task_cleanups_due", "pipeline_task_cleanups", ["state", "last_attempt_at"])


def downgrade() -> None:
    # An earlier release neither retries these, knows the completion work they hold, nor watches a Job
    # that may still run: refuse while any is unresolved rather than lose it (operator guide, rollback).
    unfinished = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM pipeline_task_cleanups "
                "WHERE state IN ('pending', 'abandoned') OR completion_pending OR job_may_run"
            )
        )
        .scalar()
    )
    if unfinished:
        raise RuntimeError(
            f"{unfinished} pipeline task cleanup(s) are unfinished. Let the monitor finish them, or follow "
            "the rollback steps in docs/operations/pipeline-diagnostics.md, before downgrading below 160."
        )
    op.drop_index("ix_pipeline_task_cleanups_due", table_name="pipeline_task_cleanups")
    op.drop_table("pipeline_task_cleanups")
