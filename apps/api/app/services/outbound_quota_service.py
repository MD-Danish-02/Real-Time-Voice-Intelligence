"""Atomic, persistent daily outbound dial-attempt quota helpers."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduling import OutboundDailyUsage

QUOTA_TIMEZONE = ZoneInfo("Asia/Kolkata")
CALL_MODES = frozenset({"automatic"})


def quota_day(now: datetime | None = None) -> date:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(QUOTA_TIMEZONE).date()


def next_quota_reset_utc(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(QUOTA_TIMEZONE)
    next_local_midnight = datetime.combine(local.date() + timedelta(days=1), time.min, QUOTA_TIMEZONE)
    return next_local_midnight.astimezone(timezone.utc)


async def reserve_daily_attempt(
    db: AsyncSession, *, call_mode: str, limit: int, now: datetime | None = None,
) -> bool:
    """Atomically consume one daily attempt, returning false if the cap is already reached."""
    if call_mode not in CALL_MODES:
        raise ValueError("Invalid outbound quota mode")
    if limit < 1:
        return False
    bind = db.get_bind()
    dialect = bind.dialect.name
    insert = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None
    if insert is None:
        raise RuntimeError("Outbound quotas require PostgreSQL or SQLite upsert support")
    table = OutboundDailyUsage.__table__
    timestamp = now or datetime.now(timezone.utc)
    stmt = insert(table).values(
        usage_date=quota_day(timestamp), call_mode=call_mode, attempts=1, updated_at=timestamp,
    ).on_conflict_do_update(
        index_elements=[table.c.usage_date, table.c.call_mode],
        set_={"attempts": table.c.attempts + 1, "updated_at": timestamp},
        where=table.c.attempts < limit,
    ).returning(table.c.attempts)
    result = await db.execute(stmt)
    return result.scalar_one_or_none() is not None


async def daily_attempts(db: AsyncSession, *, call_mode: str, now: datetime | None = None) -> int:
    result = await db.execute(select(OutboundDailyUsage.attempts).where(
        OutboundDailyUsage.usage_date == quota_day(now),
        OutboundDailyUsage.call_mode == call_mode,
    ))
    return int(result.scalar_one_or_none() or 0)


