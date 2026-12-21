"""cellxgene viewer workloads: the UID of each attempt's own key Secret.

Revision ID: 163
Revises: 162
Create Date: 2026-12-19

Additive only: one nullable column. Every viewer resource a release deletes (Deployment, Service, key Secret) is
deleted only under the UID recorded for it; this records the key Secret's. Nothing is backfilled: an attempt
without one has its Secret identified (inside its creation window) before it is released, or removed with its
Deployment by its owner reference.
"""

import sqlalchemy as sa
from alembic import op

revision = "163"
down_revision = "162"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cellxgene_viewer_workloads", sa.Column("key_secret_uid", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("cellxgene_viewer_workloads", "key_secret_uid")
