"""Backfill current-day outbound attempts into the persistent quota counter.

Existing calls created before the daily quota feature must still count against
today's limits. Historical rows do not record whether a call was manual or
automatic, so this conservatively attributes all of today's outbound calls to
the automatic bucket. That protects the automatic trial-credit cap; the total
daily cap also includes the same attempts.
"""

from alembic import op
import sqlalchemy as sa


revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(sa.text("""
        INSERT INTO outbound_daily_usage (usage_date, call_mode, attempts, updated_at)
        SELECT local_day, 'automatic', attempts, now()
        FROM (
            SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS local_day,
                   COUNT(*)::integer AS attempts
            FROM calls
            WHERE direction = 'outbound'
              AND created_at IS NOT NULL
              AND (created_at AT TIME ZONE 'Asia/Kolkata')::date =
                  (now() AT TIME ZONE 'Asia/Kolkata')::date
            GROUP BY (created_at AT TIME ZONE 'Asia/Kolkata')::date
        ) AS current_day_calls
        ON CONFLICT (usage_date, call_mode) DO UPDATE
        SET attempts = GREATEST(outbound_daily_usage.attempts, EXCLUDED.attempts),
            updated_at = now()
    """))


def downgrade():
    # Do not delete quota audit data during rollback.
    pass
