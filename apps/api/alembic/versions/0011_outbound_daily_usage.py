"""Add persistent daily outbound attempt counters.

Revision ID: 0011
Revises: 0010
"""
from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "outbound_daily_usage",
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("call_mode", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("usage_date", "call_mode", name="pk_outbound_daily_usage"),
        sa.CheckConstraint("call_mode IN ('automatic', 'manual')", name="ck_outbound_daily_usage_mode"),
        sa.CheckConstraint("attempts >= 0", name="ck_outbound_daily_usage_attempts_nonnegative"),
    )


def downgrade():
    op.drop_table("outbound_daily_usage")
