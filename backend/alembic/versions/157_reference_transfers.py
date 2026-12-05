"""Reference Dataset transfers: durable output bindings and the URL-import manifest.

Revision ID: 157
Revises: 156
Create Date: 2026-12-04

Additive only. ``upload_checkpoints`` gains the dataset and transfer operation a reference output
file belongs to, with one checkpoint per (operation, file). ``reference_datasets`` gains the
operation that wrote it. Two new tables hold a transfer operation and the chunks a URL import staged.

Backfill: an existing reference upload checkpoint is bound to the dataset whose file row names its
object (``storage_uri`` or the legacy ``gcs_uri`` mirror). No operation token is invented for it, so
legacy ownership never authorizes cleanup beyond the checkpoint's own exact object. Data file and Lab
Document checkpoints, and every other existing row, are unchanged.
"""

import sqlalchemy as sa
from alembic import op

revision = "157"
down_revision = "156"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("upload_checkpoints", sa.Column("reference_dataset_id", sa.Integer, nullable=True))
    op.add_column("upload_checkpoints", sa.Column("reference_operation", sa.String(36), nullable=True))
    op.create_index(
        "uq_upload_checkpoints_reference_output",
        "upload_checkpoints",
        ["reference_operation", "filename"],
        unique=True,
        postgresql_where=sa.text("reference_operation IS NOT NULL"),
    )
    op.add_column("reference_datasets", sa.Column("transfer_operation", sa.String(36), nullable=True))
    op.execute(
        """
        UPDATE upload_checkpoints AS cp
        SET reference_dataset_id = f.reference_dataset_id
        FROM reference_dataset_files AS f
        WHERE cp.purpose = 'reference'
          AND cp.reference_dataset_id IS NULL
          AND (f.storage_uri = cp.source_uri OR f.gcs_uri = cp.source_uri)
        """
    )

    op.create_table(
        "reference_transfer_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reference_dataset_id", sa.Integer, nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default=sa.text("'running'")),
        sa.Column("source_url", sa.Text, nullable=True),
        sa.Column("source_md5_url", sa.Text, nullable=True),
        # Fernet ciphertext (EncryptedString in the model).
        sa.Column("auth_header", sa.Text, nullable=True),
        sa.Column("extract_mode", sa.String(8), nullable=True),
        sa.Column("source_attempt", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("committed_offset", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("source_length", sa.BigInteger, nullable=True),
        sa.Column("source_validator", sa.Text, nullable=True),
        sa.Column("download_complete", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("source_md5", sa.String(64), nullable=True),
        sa.Column("lease_token", sa.String(36), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_category", sa.String(48), nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("kind IN ('upload', 'import', 'recovery')", name="ck_reference_transfer_operations_kind"),
        sa.CheckConstraint(
            "state IN ('running', 'verifying', 'cancel_requested', 'cancelled', 'failed', 'completed', "
            "'recovery_required')",
            name="ck_reference_transfer_operations_state",
        ),
        sa.CheckConstraint(
            "extract_mode IS NULL OR extract_mode IN ('none', 'gzip', 'tar', 'tar.gz')",
            name="ck_reference_transfer_operations_extract",
        ),
    )
    op.create_index("ix_reference_transfer_operations_state", "reference_transfer_operations", ["state"])

    op.create_table(
        "reference_import_chunks",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "operation_id",
            sa.String(36),
            sa.ForeignKey("reference_transfer_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("source_offset", sa.BigInteger, nullable=False),
        sa.Column("size_bytes", sa.Integer, nullable=False),
        sa.Column("uri", sa.Text, nullable=False),
        sa.Column("version", sa.String(255), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'planned'")),
        sa.UniqueConstraint("operation_id", "attempt", "ordinal", name="uq_reference_import_chunks_place"),
        sa.CheckConstraint("state IN ('planned', 'written', 'removed')", name="ck_reference_import_chunks_state"),
    )


def downgrade() -> None:
    op.drop_table("reference_import_chunks")
    op.drop_index("ix_reference_transfer_operations_state", table_name="reference_transfer_operations")
    op.drop_table("reference_transfer_operations")
    op.drop_column("reference_datasets", "transfer_operation")
    op.drop_index("uq_upload_checkpoints_reference_output", table_name="upload_checkpoints")
    op.drop_column("upload_checkpoints", "reference_operation")
    op.drop_column("upload_checkpoints", "reference_dataset_id")
