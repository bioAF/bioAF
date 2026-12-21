"""What one cellxgene publication attempt created on a cluster (private; never in an API response).

Written and committed before anything is created, then updated with the UIDs the cluster returned,
the latest observation, and cleanup progress. Not a foreign key to the publication: File deletion
removes publication rows, and this record must outlive them for operator inventory (step 10, stage 7).

States: ``creating`` (recorded, creation not confirmed), ``observing`` (created, starting),
``serving`` (ready), ``releasing`` (a cleanup was requested and is not yet confirmed), ``released``
(confirmed gone), ``retained`` (left for an operator: its publication was deleted with its File, or
its ownership could not be verified).
"""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CellxgeneViewerWorkload(Base):
    __tablename__ = "cellxgene_viewer_workloads"
    __table_args__ = (
        CheckConstraint(
            "state IN ('creating', 'observing', 'serving', 'releasing', 'released', 'retained')",
            name="ck_cellxgene_viewer_workloads_state",
        ),
        UniqueConstraint("publication_id", "attempt", name="uq_cellxgene_viewer_workloads_attempt"),
        Index("ix_cellxgene_viewer_workloads_state", "state", "updated_at"),
        Index("ix_cellxgene_viewer_workloads_publication", "publication_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(Integer, ForeignKey("organizations.id"), nullable=False)
    publication_id: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt: Mapped[str] = mapped_column(String(32), nullable=False)
    cluster_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    namespace: Mapped[str] = mapped_column(String(100), nullable=False)
    deployment_name: Mapped[str] = mapped_column(String(255), nullable=False)
    service_name: Mapped[str] = mapped_column(String(255), nullable=False)
    deployment_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    service_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    key_secret_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dataset_version: Mapped[str | None] = mapped_column(String(255), nullable=True)
    startup_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    address_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="creating", server_default="creating")
    cleanup_cause: Mapped[str | None] = mapped_column(String(32), nullable=True)
    accessible: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    observation: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    publication_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
