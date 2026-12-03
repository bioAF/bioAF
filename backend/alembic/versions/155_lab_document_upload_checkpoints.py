"""Keep everything a Lab Document upload needs on its checkpoint.

Revision ID: 155
Revises: 154
Create Date: 2026-12-02

A document upload was finished from an in-process dictionary, so a restart between upload and
filing lost it. The checkpoint now carries the declared MIME type, and once filed, which document
and version the upload became (``document_id``, ``document_version``) and what it was filed as
(``document_intent``: ``new_document`` or ``new_version``), so a repeated filing returns the same
result and a different one is refused. A document is saved only with its MD5: when storage reports
no trustworthy MD5 for a received upload, ``digest_due_at`` marks it for a pinned read of the stored
bytes and ``source_streamed_md5`` records the result (kept apart from the provider's own
``source_native_md5``). ``published_destinations`` lists every location a filing attempt may have published a copy to,
recorded before the copy: an entry stays until the copy there is confirmed gone, so recovery and
cancellation always know every copy, however many attempts failed.

Every column is nullable. Existing checkpoints (data files, references, earlier documents) carry
none, and nothing is backfilled or invented.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "155"
down_revision = "154"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("upload_checkpoints", sa.Column("mime_type", sa.String(255), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("document_intent", sa.String(16), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("document_id", sa.Integer(), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("document_version", sa.Integer(), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("digest_due_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("published_destinations", postgresql.JSONB(), nullable=True))
    op.add_column("upload_checkpoints", sa.Column("source_streamed_md5", sa.String(64), nullable=True))
    op.create_check_constraint(
        "ck_upload_checkpoints_document_intent",
        "upload_checkpoints",
        "document_intent IS NULL OR document_intent IN ('new_document', 'new_version')",
    )
    op.create_index(
        "ix_upload_checkpoints_digest_due",
        "upload_checkpoints",
        ["digest_due_at"],
        postgresql_where=sa.text("digest_due_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_upload_checkpoints_digest_due", table_name="upload_checkpoints")
    op.drop_constraint("ck_upload_checkpoints_document_intent", "upload_checkpoints", type_="check")
    for column in (
        "source_streamed_md5",
        "published_destinations",
        "digest_due_at",
        "document_version",
        "document_id",
        "document_intent",
        "mime_type",
    ):
        op.drop_column("upload_checkpoints", column)
