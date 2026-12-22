from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class EnvironmentVersion(Base):
    __tablename__ = "environment_versions"
    __table_args__ = (
        UniqueConstraint("environment_id", "version_number", "build_number", name="uq_env_version_build"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    environment_id: Mapped[int] = mapped_column(Integer, ForeignKey("environments.id"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    build_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default="draft")
    definition_format: Mapped[str] = mapped_column(String(50), nullable=False)
    definition_content: Mapped[str] = mapped_column(Text, nullable=False)
    build_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_uri: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Plan 03.5B: what this version's successful build proved under the notebook runtime contract
    # (notebook_runtime.capability_from_build, from the build's own evidence and digest). Null: built
    # before the contract, or not a notebook.
    notebook_capability: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Step 11: a Work Node build's submission (attempt, image name, build ID) and, once verified, the
    # immutable provider ID of the owned image it produced (``vm_image_evidence``). Null for other builds
    # and for versions built before it.
    vm_image: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # The template revision this version's definition is, unmodified; null when user-managed.
    template_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=True
    )

    environment = relationship("Environment", back_populates="versions")
    created_by = relationship("User", lazy="selectin")
