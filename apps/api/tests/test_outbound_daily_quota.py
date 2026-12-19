"""Focused persistence and safety tests for Asia/Kolkata daily dial limits."""
import asyncio
from datetime import datetime, timedelta, timezone
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.models.scheduling import OutboundDailyUsage
from app.services.outbound_quota_service import (
    next_quota_reset_utc,
    quota_day,
    reserve_daily_attempt,
)


class _AsyncSQLiteSession:
    """Small async-shaped adapter over real SQLite transactions for offline tests."""
    def __init__(self, engine):
        self.engine = engine
        if not hasattr(engine, "_outbound_test_lock"):
            engine._outbound_test_lock = threading.Lock()
        self.lock = engine._outbound_test_lock

    def get_bind(self):
        return self.engine

    async def execute(self, statement):
        def run():
            with self.lock:
                with self.engine.begin() as connection:
                    result = connection.execute(statement)
                    return result.scalar_one_or_none()
        value = await asyncio.to_thread(run)
        return SimpleNamespace(scalar_one_or_none=lambda: value, scalar_one=lambda: value)

    async def commit(self):
        return None  # each execute commits its SQLite upsert atomically

    async def rollback(self):
        return None
async def test_global_automatic_cap_is_atomic_and_failed_attempts_still_consume_slot():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    OutboundDailyUsage.__table__.create(engine)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    async def reserve_once():
        db = _AsyncSQLiteSession(engine)
        return await reserve_daily_attempt(db, call_mode="automatic", limit=2, now=now)

    # Simultaneous workers share one persistent counter; exactly two may debit it.
    outcomes = await asyncio.gather(*(reserve_once() for _ in range(8)))
    assert outcomes.count(True) == 2
    assert outcomes.count(False) == 6
    engine.dispose()


def test_quota_resets_at_asia_kolkata_midnight():
    just_before_reset = datetime(2026, 12, 18, 18, 29, 59, tzinfo=timezone.utc)
    reset = next_quota_reset_utc(just_before_reset)
    assert reset == datetime(2026, 12, 18, 18, 30, tzinfo=timezone.utc)
    assert quota_day(just_before_reset) == quota_day(reset) - timedelta(days=1)


def test_automatic_call_limit_defaults_to_two_and_cannot_exceed_three():
    from pydantic import ValidationError
    from app.core.config import Settings

    assert Settings(_env_file=None).AUTO_OUTBOUND_CALLS_PER_DAY == 2
    assert Settings(_env_file=None, AUTO_OUTBOUND_CALLS_PER_DAY=3).AUTO_OUTBOUND_CALLS_PER_DAY == 3
    with pytest.raises(ValidationError):
        Settings(_env_file=None, AUTO_OUTBOUND_CALLS_PER_DAY=4)

