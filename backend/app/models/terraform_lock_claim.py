"""bioAF's durable record of one Terraform state lock it took or was about to take.

A claim is committed before ``terraform init`` (``preparing``: the module and backend bioAF is about to
use, whose init may leave the backend's own init lock) and before the lock object is written, so a crash
at any point leaves evidence of exactly which lock bioAF may own. A claim is ``claiming`` while the
create-only write is unconfirmed,
``held`` while bioAF owns the lock object, and ``settled`` once the lock is confirmed released or
confirmed not bioAF's. At most one unsettled claim exists per lock object: an unresolved claim blocks
the next claim on that object until recovery settles it.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

CLAIM_STATUSES = ("preparing", "claiming", "held", "settled")


class TerraformLockClaim(Base):
    __tablename__ = "terraform_lock_claims"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    operation_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("infrastructure_operations.id", ondelete="SET NULL"), nullable=True
    )
    # Not a foreign key: the claim is committed before the run's own transaction is.
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    command: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(8), nullable=False)
    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    module: Mapped[str] = mapped_column(String(100), nullable=False)
    workspace: Mapped[str] = mapped_column(String(32), nullable=False)
    state_key: Mapped[str] = mapped_column(String(512), nullable=False)
    lock_key: Mapped[str] = mapped_column(String(512), nullable=False)
    payload_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # The ID bioAF writes into the lock payload: unique, so the payload proves the lock is this claim's.
    lock_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    # The backend container and process that took the lock (runner_identity.current_runner()).
    runner: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # The latest observed or settled outcome (terraform_lock.Outcome).
    outcome: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # What proved every Terraform child under this claim exited, once something did.
    exit_proof: Mapped[str | None] = mapped_column(String(24), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('preparing', 'claiming', 'held', 'settled')", name="ck_terraform_lock_claims_status"
        ),
        CheckConstraint("command IN ('plan', 'apply', 'destroy')", name="ck_terraform_lock_claims_command"),
        # One unresolved claim per lock object.
        Index(
            "uq_terraform_lock_claims_unsettled",
            "bucket",
            "lock_key",
            unique=True,
            postgresql_where=text("status <> 'settled'"),
        ),
        Index("ix_terraform_lock_claims_operation", "operation_id"),
        Index("ix_terraform_lock_claims_run", "run_id"),
    )
