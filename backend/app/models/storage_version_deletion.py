"""Destroy Storage's durable record of each stored version it has asked the provider to delete.

Emptying a versioned bucket deletes entries a chunk at a time. Before each provider call, every
entry in the chunk is recorded here as ``pending`` (intent); after the call, its outcome replaces
that: ``deleted`` (confirmed gone), ``refused`` (retention, Object Lock, a hold, or permission), or
``unknown`` (the call failed or its reply was lost). A restart or lost reply leaves entries
``pending`` or ``unknown``; a later complete listing pass that does not list them proves they are gone
(a version, once absent, never returns), so they become ``deleted`` without being counted twice.

The record is keyed by bucket, object and opaque version. A bucket name carries its storage
generation, so a row never applies to another installation's or generation's bucket. Storage is
installation-level, so rows are not Organization-owned. Rows are kept until the storage destroy has
succeeded (its operation then holds the totals); until then they are the evidence of confirmed
progress across retries.

``StorageFileReconciliation`` is the separate record of Files whose readability must be checked
after a deletion changed their key (a removed version or delete marker can hide or expose bytes).
A check that cannot be answered stays ``pending`` and is retried; ``marked_file_ids`` lists the Files
this teardown marked deleted, so a key that becomes readable again unmarks exactly those.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

VERSION_DELETION_OUTCOMES = ("pending", "deleted", "refused", "unknown")
VERSION_DELETION_KINDS = ("object", "delete_marker")


class StorageVersionDeletion(Base):
    __tablename__ = "storage_version_deletions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    operation_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("infrastructure_operations.id", ondelete="SET NULL"), nullable=True
    )
    bucket_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_uri: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(String(1100), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The listing pass that last listed this entry: a complete pass that did not list a pending or
    # unknown entry proves it is gone.
    pass_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("bucket_name", "storage_uri", "version", name="uq_storage_version_deletions_entry"),
        CheckConstraint(
            "outcome IN ('pending', 'deleted', 'refused', 'unknown')", name="ck_storage_version_deletions_outcome"
        ),
        CheckConstraint("kind IN ('object', 'delete_marker')", name="ck_storage_version_deletions_kind"),
        Index("ix_storage_version_deletions_bucket_outcome", "bucket_name", "outcome"),
    )


class StorageFileReconciliation(Base):
    __tablename__ = "storage_file_reconciliations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    bucket_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_uri: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    marked_file_ids: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("bucket_name", "storage_uri", name="uq_storage_file_reconciliations_key"),
        CheckConstraint("state IN ('pending', 'done')", name="ck_storage_file_reconciliations_state"),
        Index("ix_storage_file_reconciliations_bucket_state", "bucket_name", "state"),
    )
