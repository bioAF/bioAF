"""Terraform lock claims: bioAF's durable record of each Terraform state lock it takes.

Revision ID: 158
Revises: 157
Create Date: 2026-12-11

Additive only: one new table. A claim is committed before bioAF writes a lock object, and settles once
the lock is confirmed released or confirmed not bioAF's. Nothing is backfilled: a run from an earlier
release has no claim, so its lock is never treated as bioAF's without an administrator's review.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "158"
down_revision = "157"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "terraform_lock_claims",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "operation_id",
            sa.BigInteger,
            sa.ForeignKey("infrastructure_operations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("run_id", sa.Integer, nullable=True),
        sa.Column("command", sa.String(16), nullable=False),
        sa.Column("provider", sa.String(8), nullable=False),
        sa.Column("scope", sa.String(255), nullable=False),
        sa.Column("bucket", sa.String(255), nullable=False),
        sa.Column("module", sa.String(100), nullable=False),
        sa.Column("workspace", sa.String(32), nullable=False),
        sa.Column("state_key", sa.String(512), nullable=False),
        sa.Column("lock_key", sa.String(512), nullable=False),
        sa.Column("payload_path", sa.String(1024), nullable=False),
        sa.Column("lock_id", sa.String(36), nullable=False, unique=True),
        sa.Column("runner", postgresql.JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=True),
        sa.Column("exit_proof", sa.String(24), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('preparing', 'claiming', 'held', 'settled')", name="ck_terraform_lock_claims_status"
        ),
        sa.CheckConstraint("command IN ('plan', 'apply', 'destroy')", name="ck_terraform_lock_claims_command"),
    )
    op.create_index(
        "uq_terraform_lock_claims_unsettled",
        "terraform_lock_claims",
        ["bucket", "lock_key"],
        unique=True,
        postgresql_where=sa.text("status <> 'settled'"),
    )
    op.create_index("ix_terraform_lock_claims_operation", "terraform_lock_claims", ["operation_id"])
    op.create_index("ix_terraform_lock_claims_run", "terraform_lock_claims", ["run_id"])


def downgrade() -> None:
    op.drop_table("terraform_lock_claims")
