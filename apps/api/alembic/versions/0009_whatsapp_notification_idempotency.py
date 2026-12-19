"""Add idempotency and provider attribution to WhatsApp outbox rows.

Revision ID: 0009
Revises: 0008
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("whatsapp_messages", sa.Column("provider", sa.String(length=32), nullable=True))
    op.add_column("whatsapp_messages", sa.Column("idempotency_key", sa.String(length=255), nullable=True))
    op.create_unique_constraint(
        "uq_whatsapp_tenant_idempotency", "whatsapp_messages", ["tenant_id", "idempotency_key"]
    )


def downgrade():
    op.drop_constraint("uq_whatsapp_tenant_idempotency", "whatsapp_messages", type_="unique")
    op.drop_column("whatsapp_messages", "idempotency_key")
    op.drop_column("whatsapp_messages", "provider")
