"""Infrastructure operations record each Terraform process they launch.

Revision ID: 161
Revises: 160
Create Date: 2026-12-16

Additive only: one JSON list per operation, empty by default. Each entry names the run, the action
(apply or destroy) and the module, written and committed on the operation before the process starts.
It is the durable record that Terraform may have acted: a run with a recorded launch is never applied
again, and an operation whose launch has no recorded outcome requires recovery.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "161"
down_revision = "160"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "infrastructure_operations",
        sa.Column("terraform_launches", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column("infrastructure_operations", "terraform_launches")
