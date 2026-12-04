"""Durable records of one Reference Dataset transfer operation and its staged source chunks.

A transfer operation (``kind``: ``upload``, ``import`` or ``recovery``) is the unit every output
file's checkpoint is bound to (``UploadCheckpoint.reference_operation``). Its token appears in the
dataset's object prefix, so only this operation ever writes there.

A URL import stages the downloaded source in bounded chunks under its own operation-owned prefix
outside the dataset's files. Each chunk's place is recorded (``planned``) before it is written and
its pinned version after (``written``); the durable resume offset only ever counts written chunks.
A restart reconciles planned chunks against storage before writing again, and cleanup removes
chunks only by their recorded versions.

``state``:
- ``running``: work may still write (a worker, or a restart that has not reconciled yet).
- ``verifying``: every output is written and bioAF is reading MD5s; nothing more is written.
- ``cancel_requested``: cancellation recorded; the worker stops and settles its writes.
- ``cancelled`` / ``failed``: settled; the chunks are removed and nothing more is written.
- ``completed``: the dataset was finalized from verified files.
- ``recovery_required``: bioAF could not prove what this operation wrote (a missing or mismatched
  binding); it keeps counting as a writer and nothing is deleted until an operator decides.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.types import EncryptedString

TRANSFER_KINDS = ("upload", "import", "recovery")
TRANSFER_STATES = (
    "running",
    "verifying",
    "cancel_requested",
    "cancelled",
    "failed",
    "completed",
    "recovery_required",
)
# States in which the operation may still change storage (a writer for Destroy Storage).
WRITING_STATES = ("running", "cancel_requested", "recovery_required")


class ReferenceTransferOperation(Base):
    __tablename__ = "reference_transfer_operations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(Integer, ForeignKey("organizations.id"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Not a foreign key: the operation's evidence outlives a cancelled or removed dataset row.
    reference_dataset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, server_default=text("'running'"))
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_md5_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A credential the user supplied for the source (never logged, never sent to another origin).
    auth_header: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    extract_mode: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # The source download: which attempt's chunks are current, how many bytes are durably staged,
    # and what identifies the source version (an ETag or Last-Modified validator).
    source_attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    committed_offset: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    source_length: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_validator: Mapped[str | None] = mapped_column(Text, nullable=True)
    download_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    source_md5: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # One worker at a time: a claim (token + lease) taken by one conditional update.
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("kind IN ('upload', 'import', 'recovery')", name="ck_reference_transfer_operations_kind"),
        CheckConstraint(
            "state IN ('running', 'verifying', 'cancel_requested', 'cancelled', 'failed', 'completed', "
            "'recovery_required')",
            name="ck_reference_transfer_operations_state",
        ),
        CheckConstraint(
            "extract_mode IS NULL OR extract_mode IN ('none', 'gzip', 'tar', 'tar.gz')",
            name="ck_reference_transfer_operations_extract",
        ),
        Index("ix_reference_transfer_operations_state", "state"),
    )


class ReferenceImportChunk(Base):
    __tablename__ = "reference_import_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    operation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("reference_transfer_operations.id", ondelete="CASCADE"), nullable=False
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    source_offset: Mapped[int] = mapped_column(BigInteger, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    uri: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str | None] = mapped_column(String(255), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'planned'"))

    __table_args__ = (
        UniqueConstraint("operation_id", "attempt", "ordinal", name="uq_reference_import_chunks_place"),
        CheckConstraint("state IN ('planned', 'written', 'removed')", name="ck_reference_import_chunks_state"),
    )
