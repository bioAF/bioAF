"""Infrastructure operation exclusion: a partial unique index instead of a unique constraint.

Revision ID: 159
Revises: 158
Create Date: 2026-12-16

The rule is unchanged: at most one operation holds ``exclusive_slot`` (1) at a time; NULL never
conflicts. A full unique constraint makes the column a key column, so clearing it (settling an
operation) needs PostgreSQL's strongest row lock, which waits for every open transaction that wrote a
row referencing the operation (a Terraform run linked to it). A streaming apply's request transaction
is one of those and only ends after the operation settles, so the two waited for each other forever.
A partial unique index enforces the same rule without making the column a key.
"""

from alembic import op

revision = "159"
down_revision = "158"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_infrastructure_operations_exclusive_slot_held",
        "infrastructure_operations",
        ["exclusive_slot"],
        unique=True,
        postgresql_where="exclusive_slot IS NOT NULL",
    )
    op.drop_constraint("uq_infrastructure_operations_exclusive_slot", "infrastructure_operations", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint(
        "uq_infrastructure_operations_exclusive_slot", "infrastructure_operations", ["exclusive_slot"]
    )
    op.drop_index("uq_infrastructure_operations_exclusive_slot_held", table_name="infrastructure_operations")
