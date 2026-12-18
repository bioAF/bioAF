"""cellxgene viewer workloads: private record of what each publication attempt created on a cluster.

Revision ID: 162
Revises: 161
Create Date: 2026-12-17

Additive only: one new table, one row per publication attempt, written before anything is created.
It carries the cluster instance, namespace, resource names and UIDs, the dataset object version, the
startup deadline, and cleanup progress. It has no foreign key to the publication on purpose: deleting
a File deletes its publication rows, and this record must survive that for operator inventory. Nothing
is backfilled; publications from earlier releases keep their verified legacy handling. The downgrade
refuses while any recorded viewer is not confirmed released.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "162"
down_revision = "161"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cellxgene_viewer_workloads",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        # Deliberately not a foreign key: the record outlives the publication row (see module docstring).
        sa.Column("publication_id", sa.Integer, nullable=False),
        sa.Column("attempt", sa.String(32), nullable=False),
        sa.Column("cluster_instance", sa.String(64), nullable=True),
        sa.Column("namespace", sa.String(100), nullable=False),
        sa.Column("deployment_name", sa.String(255), nullable=False),
        sa.Column("service_name", sa.String(255), nullable=False),
        sa.Column("deployment_uid", sa.String(64), nullable=True),
        sa.Column("service_uid", sa.String(64), nullable=True),
        sa.Column("dataset_version", sa.String(255), nullable=True),
        sa.Column("startup_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("address_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="creating"),
        sa.Column("cleanup_cause", sa.String(32), nullable=True),
        sa.Column("accessible", sa.Boolean, nullable=True),
        sa.Column("observation", postgresql.JSONB, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("publication_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('creating', 'observing', 'serving', 'releasing', 'released', 'retained')",
            name="ck_cellxgene_viewer_workloads_state",
        ),
        sa.UniqueConstraint("publication_id", "attempt", name="uq_cellxgene_viewer_workloads_attempt"),
    )
    op.create_index("ix_cellxgene_viewer_workloads_state", "cellxgene_viewer_workloads", ["state", "updated_at"])
    op.create_index("ix_cellxgene_viewer_workloads_publication", "cellxgene_viewer_workloads", ["publication_id"])


def downgrade() -> None:
    # An earlier release knows nothing of these records: refuse while any viewer is not confirmed
    # released rather than lose the only reference to it (docs/operations/cellxgene-viewers.md).
    unreleased = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM cellxgene_viewer_workloads WHERE state <> 'released'"))
        .scalar()
    )
    if unreleased:
        raise RuntimeError(
            f"{unreleased} cellxgene viewer(s) are not confirmed released. Unpublish them, or follow the "
            "rollback steps in docs/operations/cellxgene-viewers.md, before downgrading below 162."
        )
    op.drop_index("ix_cellxgene_viewer_workloads_publication", table_name="cellxgene_viewer_workloads")
    op.drop_index("ix_cellxgene_viewer_workloads_state", table_name="cellxgene_viewer_workloads")
    op.drop_table("cellxgene_viewer_workloads")
