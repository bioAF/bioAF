"""Destroy Storage's durable record of version deletions.

Revision ID: 156
Revises: 155
Create Date: 2026-12-03

Adds one empty table. Emptying a versioned bucket records each entry it is about to delete (intent)
and then that entry's confirmed outcome, so a lost reply, cancellation or restart is reconciled by a
later listing instead of being forgotten, and confirmed progress is counted once across retries. An
operation's ``partial_effects`` is a summary returned on every status poll and cannot hold a bucket's
per-version record. ``storage_file_reconciliations`` keeps, per changed key, whether its Files'
readability still needs checking and which Files the teardown marked deleted, so a check that could
not be answered is retried and a key that becomes readable again is unmarked. Existing installations
start with no rows; nothing is backfilled.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "156"
down_revision = "155"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storage_version_deletions",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "operation_id",
            sa.BigInteger,
            sa.ForeignKey("infrastructure_operations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("bucket_name", sa.String(255), nullable=False),
        sa.Column("storage_uri", sa.Text, nullable=False),
        sa.Column("version", sa.String(1100), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("pass_token", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("bucket_name", "storage_uri", "version", name="uq_storage_version_deletions_entry"),
        sa.CheckConstraint(
            "outcome IN ('pending', 'deleted', 'refused', 'unknown')", name="ck_storage_version_deletions_outcome"
        ),
        sa.CheckConstraint("kind IN ('object', 'delete_marker')", name="ck_storage_version_deletions_kind"),
    )
    op.create_index(
        "ix_storage_version_deletions_bucket_outcome", "storage_version_deletions", ["bucket_name", "outcome"]
    )

    op.create_table(
        "storage_file_reconciliations",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("bucket_name", sa.String(255), nullable=False),
        sa.Column("storage_uri", sa.Text, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("marked_file_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("bucket_name", "storage_uri", name="uq_storage_file_reconciliations_key"),
        sa.CheckConstraint("state IN ('pending', 'done')", name="ck_storage_file_reconciliations_state"),
    )
    op.create_index(
        "ix_storage_file_reconciliations_bucket_state", "storage_file_reconciliations", ["bucket_name", "state"]
    )


def downgrade() -> None:
    op.drop_index("ix_storage_file_reconciliations_bucket_state", table_name="storage_file_reconciliations")
    op.drop_table("storage_file_reconciliations")
    op.drop_index("ix_storage_version_deletions_bucket_outcome", table_name="storage_version_deletions")
    op.drop_table("storage_version_deletions")
