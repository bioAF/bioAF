"""Environment versions: the verified VM image a Work Node build produced.

Revision ID: 164
Revises: 163
Create Date: 2026-12-21

Additive only: one nullable JSONB column. A Work Node build records its submission (attempt, image name,
build ID) when it is submitted and the image's immutable provider ID once the poller has verified the owned,
private, available image. ``image_uri`` keeps its existing representation for readers. Nothing is
backfilled: a version built before this column is launched only after its image is verified at launch.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "164"
down_revision = "163"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("environment_versions", sa.Column("vm_image", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("environment_versions", "vm_image")
