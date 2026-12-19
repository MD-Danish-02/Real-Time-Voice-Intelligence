"""Add tenant-scoped Plivo inbound destination mappings.

Revision ID: 0008
Revises: 0007
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "inbound_numbers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("number", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False, server_default="plivo"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("provider", "number", name="uq_inbound_number_provider_number"),
    )
    op.create_index("ix_inbound_numbers_tenant_id", "inbound_numbers", ["tenant_id"])
    op.create_index("ix_inbound_numbers_number", "inbound_numbers", ["number"])


def downgrade():
    op.drop_index("ix_inbound_numbers_number", table_name="inbound_numbers")
    op.drop_index("ix_inbound_numbers_tenant_id", table_name="inbound_numbers")
    op.drop_table("inbound_numbers")
