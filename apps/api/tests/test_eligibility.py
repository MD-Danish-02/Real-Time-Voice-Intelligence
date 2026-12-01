from datetime import datetime, time, timedelta, timezone

from app.eligibility.engine import evaluate_eligibility
from app.models.lead import Lead, LeadCallState
from app.models.tenant import Tenant, TenantBusinessRules

NOW = datetime(2026, 9, 28, 6, 30, tzinfo=timezone.utc)  # Monday 12:00 IST


def build(**over):
    tenant = Tenant(name="t", slug="t", is_active=over.pop("tenant_active", True))
    rules = TenantBusinessRules(timezone="Asia/Kolkata", calling_hours_start=time(9), calling_hours_end=time(19),
                                calling_days_mask=0b0111110, max_attempts=3, retry_interval_minutes=240,
                                auto_call_enabled=True, allowed_crm_statuses="", consent_required=False)
    lead = Lead(crm_provider="mock", phone="+919876543210", normalized_phone="+919876543210", crm_status="New")
    state = LeadCallState(calling_status="not_called", attempt_count=0, do_not_call=False, eligible=True)
    for k, v in over.items():
        for obj in (tenant, rules, lead, state):
            if hasattr(obj, k):
                setattr(obj, k, v)
    return tenant, rules, lead, state


def ev(now=NOW, **kw):
    active = kw.pop("active", False)
    bypass_test_limits = kw.pop("bypass_test_limits", False)
    t, r, l, s = build(**kw)
    return evaluate_eligibility(
        tenant=t, rules=r, lead=l, call_state=s, now_utc=now,
        already_has_active_call_job=active, bypass_test_limits=bypass_test_limits,
    )


def test_new_lead_eligible():
    r = ev()
    assert (r.eligible, r.reason, r.next_action) == (True, "NEW_LEAD", "CALL")


def test_dnc_blocked():
    assert ev(do_not_call=True).reason == "DO_NOT_CALL"


def test_invalid_phone():
    assert ev(phone=None, normalized_phone=None).reason == "INVALID_PHONE"


def test_outside_hours_and_weekend(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "BYPASS_CALLING_HOURS_FOR_TESTING", False)
    assert ev(now=datetime(2026, 9, 28, 17, 0, tzinfo=timezone.utc)).reason == "OUTSIDE_CALLING_HOURS"  # 22:30 IST
    assert ev(now=datetime(2026, 9, 27, 6, 30, tzinfo=timezone.utc)).reason == "OUTSIDE_CALLING_HOURS"  # Sunday


def test_calling_hours_testing_bypass_is_opt_in_and_non_production_only(monkeypatch):
    from app.core.config import settings

    outside_hours = datetime(2026, 9, 28, 17, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "BYPASS_CALLING_HOURS_FOR_TESTING", False)
    monkeypatch.setattr(settings, "ENV", "development")
    assert ev(now=outside_hours).reason == "OUTSIDE_CALLING_HOURS"

    monkeypatch.setattr(settings, "BYPASS_CALLING_HOURS_FOR_TESTING", True)
    monkeypatch.setattr(settings, "APP_ENV", "")
    assert ev(now=outside_hours).eligible

    monkeypatch.setattr(settings, "ENV", "production")
    assert ev(now=outside_hours).reason == "OUTSIDE_CALLING_HOURS"

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert ev(now=outside_hours).reason == "OUTSIDE_CALLING_HOURS"


def test_calling_hours_testing_bypass_does_not_skip_dnc(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "BYPASS_CALLING_HOURS_FOR_TESTING", True)
    result = ev(
        now=datetime(2026, 9, 28, 17, 0, tzinfo=timezone.utc),
        do_not_call=True,
    )
    assert result.reason == "DO_NOT_CALL"


def test_retry_interval_and_max_attempts(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENV", "production")
    r = ev(attempt_count=1, last_call_at=NOW - timedelta(minutes=10))
    assert (r.reason, r.next_action) == ("RETRY_INTERVAL_NOT_REACHED", "WAIT")
    assert ev(attempt_count=1, last_call_at=NOW - timedelta(hours=5)).reason == "RETRY_DUE"
    assert ev(attempt_count=3).reason == "MAX_ATTEMPTS_REACHED"


def test_test_limit_bypass_skips_attempt_and_retry_limits():
    tenant, rules, lead, state = build(
        attempt_count=100,
        last_call_at=NOW - timedelta(minutes=10),
        next_call_at=NOW + timedelta(hours=1),
    )

    result = evaluate_eligibility(
        tenant=tenant,
        rules=rules,
        lead=lead,
        call_state=state,
        now_utc=NOW,
        bypass_test_limits=True,
    )

    assert result.eligible
    assert result.reason == "RETRY_DUE"


def test_test_limit_bypass_keeps_dnc_and_call_in_progress_guards():
    result = ev(attempt_count=100, bypass_test_limits=True)
    assert result.eligible

    assert ev(attempt_count=100, do_not_call=True, bypass_test_limits=True).reason == "DO_NOT_CALL"
    assert ev(attempt_count=100, calling_status="calling", bypass_test_limits=True).reason == "CALL_IN_PROGRESS"


def test_test_limit_bypass_does_not_skip_other_eligibility_checks():
    tenant, rules, lead, state = build(
        attempt_count=1,
        last_call_at=NOW - timedelta(minutes=10),
        next_call_at=NOW + timedelta(minutes=10),
    )
    result = evaluate_eligibility(
        tenant=tenant,
        rules=rules,
        lead=lead,
        call_state=state,
        now_utc=NOW,
        bypass_test_limits=True,
    )
    assert result.eligible

    state.do_not_call = True
    result = evaluate_eligibility(
        tenant=tenant,
        rules=rules,
        lead=lead,
        call_state=state,
        now_utc=NOW,
        bypass_test_limits=True,
    )
    assert result.reason == "DO_NOT_CALL"


def test_callback_not_due_then_due():
    assert ev(callback_at=NOW + timedelta(hours=1)).reason == "CALLBACK_NOT_DUE"
    assert ev(callback_at=NOW - timedelta(minutes=1)).reason == "CALLBACK_DUE"


def test_status_rules():
    assert ev(crm_status="Do Not Call").reason == "CRM_STATUS_NOT_ALLOWED"
    assert ev(crm_status="Hot", allowed_crm_statuses="New,Follow-up").reason == "CRM_STATUS_NOT_ALLOWED"
    assert ev(crm_status="new", allowed_crm_statuses="New").eligible


def test_active_job_calling_inactive_tenant_autocall():
    assert ev(active=True).reason == "ALREADY_QUEUED_OR_CALLING"
    assert ev(calling_status="calling").reason == "CALL_IN_PROGRESS"
    assert ev(tenant_active=False).reason == "TENANT_INACTIVE"
    assert ev(auto_call_enabled=False).reason == "AUTO_CALL_DISABLED"


def test_active_call_lock_bypass_is_opt_in_and_non_production_only(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    assert ev(active=True).reason == "ALREADY_QUEUED_OR_CALLING"
    assert ev(calling_status="calling").reason == "CALL_IN_PROGRESS"

    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)
    assert ev(active=True).eligible
    assert ev(calling_status="calling").eligible

    monkeypatch.setattr(settings, "ENV", "production")
    assert ev(active=True).reason == "ALREADY_QUEUED_OR_CALLING"
    assert ev(calling_status="calling").reason == "CALL_IN_PROGRESS"

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert ev(active=True).reason == "ALREADY_QUEUED_OR_CALLING"
    assert ev(calling_status="calling").reason == "CALL_IN_PROGRESS"

    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "ENV", "unknown")
    assert ev(active=True).reason == "ALREADY_QUEUED_OR_CALLING"
    assert ev(calling_status="calling").reason == "CALL_IN_PROGRESS"


def test_active_call_lock_bypass_does_not_skip_dnc(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)

    assert ev(active=True, calling_status="calling", do_not_call=True).reason == "DO_NOT_CALL"


def test_active_call_lock_bypass_skips_stale_redis_queue_lock_only_in_non_production(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from app.core.config import settings
    from app.eligibility.engine import EligibilityResult
    from app.services import eligibility_service

    class LockedRedis:
        set_calls = 0
        delete_calls = 0

        async def set(self, *args, **kwargs):
            self.set_calls += 1
            return False

        async def delete(self, *args, **kwargs):
            self.delete_calls += 1
            return 1

    tenant, rules, lead, state = build()
    fake_redis = LockedRedis()
    added_jobs = []
    db = SimpleNamespace(add=added_jobs.append, commit=AsyncMock())
    monkeypatch.setattr(eligibility_service, "_get_redis", lambda: fake_redis)
    monkeypatch.setattr(
        eligibility_service,
        "check_eligibility",
        AsyncMock(return_value=EligibilityResult(True, "NEW_LEAD", "CALL")),
    )

    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    queued, reason = asyncio.run(
        eligibility_service.enqueue_call_if_eligible(db, tenant, rules, lead, state)
    )
    assert (queued, reason) == (False, "ALREADY_LOCKED")
    assert fake_redis.set_calls == 1

    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)
    queued, reason = asyncio.run(
        eligibility_service.enqueue_call_if_eligible(db, tenant, rules, lead, state)
    )
    assert (queued, reason) == (True, "NEW_LEAD")
    assert fake_redis.set_calls == 1  # bypass does not acquire or delete another owner's lock
    assert fake_redis.delete_calls == 0  # bypass never deletes a lock it did not acquire
    assert added_jobs[-1].status == "testing_pending"

    monkeypatch.setattr(settings, "APP_ENV", "production")
    queued, reason = asyncio.run(
        eligibility_service.enqueue_call_if_eligible(db, tenant, rules, lead, state)
    )
    assert (queued, reason) == (False, "ALREADY_LOCKED")
    assert fake_redis.set_calls == 2


def test_queue_integrity_error_reports_active_lead_constraint_not_idempotency(monkeypatch):
    import asyncio
    import uuid
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from sqlalchemy.exc import IntegrityError

    from app.core.config import settings
    from app.eligibility.engine import EligibilityResult
    from app.services import eligibility_service

    driver_error = RuntimeError("synthetic driver error")
    driver_error.constraint_name = "uq_call_jobs_one_active_per_lead"
    wrapper = RuntimeError("synthetic DBAPI wrapper")
    wrapper.__cause__ = driver_error

    class FakeDB:
        def __init__(self):
            self.added = []
            self.commit = AsyncMock(side_effect=IntegrityError("insert", {}, wrapper))
            self.rollback = AsyncMock()

        def add(self, value):
            self.added.append(value)

    tenant_id = uuid.uuid4()
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    state = SimpleNamespace(attempt_count=0, calling_status="not_called")
    db = FakeDB()
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)
    monkeypatch.setattr(eligibility_service, "_get_redis", Mock(side_effect=AssertionError("bypass should skip Redis")))
    monkeypatch.setattr(
        eligibility_service,
        "check_eligibility",
        AsyncMock(return_value=EligibilityResult(True, "NEW_LEAD", "CALL")),
    )

    queued, reason = asyncio.run(
        eligibility_service.enqueue_call_if_eligible(
            db,
            SimpleNamespace(),
            SimpleNamespace(),
            lead,
            state,
        )
    )

    assert (queued, reason) == (False, "ALREADY_QUEUED_OR_CALLING")
    db.rollback.assert_awaited_once()
