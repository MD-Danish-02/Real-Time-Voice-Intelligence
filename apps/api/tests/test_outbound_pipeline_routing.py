"""Routing guards proving outbound calls only use the Plivo Pipecat path."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.core.config import settings
from app.core.errors import AppError
from app.providers.telephony.base import DialResult
from app.services import call_service
import asyncio
from datetime import datetime, timezone


class _AtomicRedis:
    """In-memory Redis command semantics; no external service or credentials."""
    def __init__(self):
        self.owner = None
        self.expiry = None

    async def set(self, key, value, *, nx, ex):
        assert key == call_service._GLOBAL_OUTBOUND_LOCK_KEY and nx and ex > 0
        if self.owner is not None:
            return False
        self.owner, self.expiry = value, ex
        return True

    async def get(self, key):
        return self.owner

    async def eval(self, script, count, key, owner):
        assert count == 1 and key == call_service._GLOBAL_OUTBOUND_LOCK_KEY
        if self.owner == owner:
            self.owner = None
            return 1
        return 0


@pytest.fixture(autouse=True)
def global_guard_redis(monkeypatch):
    from app.core import redis as redis_module
    from app.services import outbound_quota_service
    redis = _AtomicRedis()
    monkeypatch.setattr(redis_module, "get_redis", lambda: redis)
    # Dispatch-routing tests isolate the global active-slot behavior; the
    # persistent counter has its own real SQLite concurrency regression tests.
    monkeypatch.setattr(outbound_quota_service, "reserve_daily_attempt", AsyncMock(return_value=True))
    return redis


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "in_progress", "completed", "failed", "canceled"])
async def test_global_guard_never_steals_uncommitted_or_active_owner(monkeypatch, status):
    from app.core import redis as redis_module
    owner, contender = uuid.uuid4(), uuid.uuid4()
    redis = SimpleNamespace(
        set=AsyncMock(side_effect=[False, True]),
        get=AsyncMock(return_value=str(owner)), eval=AsyncMock(return_value=1),
    )
    monkeypatch.setattr(redis_module, "get_redis", lambda: redis)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(True), result]),
                         get=AsyncMock(return_value=None if status is None else SimpleNamespace(status=status)))
    acquired = await call_service._acquire_global_outbound_call_lock(db, contender)
    assert acquired is (status in {"completed", "failed", "canceled"})
    if not acquired:
        redis.eval.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_guard_release_is_owner_checked(monkeypatch):
    from app.core import redis as redis_module
    redis = SimpleNamespace(eval=AsyncMock())
    monkeypatch.setattr(redis_module, "get_redis", lambda: redis)
    call_id = uuid.uuid4()
    await call_service._release_global_outbound_call_lock(call_id)
    args = redis.eval.await_args.args
    assert "GET" in args[0] and "ARGV[1]" in args[0]
    assert args[2:] == (call_service._GLOBAL_OUTBOUND_LOCK_KEY, str(call_id))


def _enable_stream_configuration(monkeypatch, *, provider="plivo"):
    import app.voice_pipeline.plivo_stream as stream_module

    monkeypatch.setattr(settings, "TELEPHONY_PROVIDER_MODE", provider)
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_ADAPTER", "tests.adapters:build_stt")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_ADAPTER", "tests.adapters:build_llm")
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_STT", False)
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", False)
    monkeypatch.setattr(settings, "TTS_PROVIDER_NAME", "piper")
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(settings, "PLIVO_AUTH_ID", "synthetic-auth-id")
    monkeypatch.setattr(settings, "PLIVO_AUTH_TOKEN", "synthetic-auth-token")
    monkeypatch.setattr(settings, "PLIVO_CALLER_ID", "+15555550100")
    monkeypatch.setattr(stream_module, "validate_stream_adapter_configuration", lambda: None)


@pytest.mark.parametrize(
    ("environment", "app_environment", "enabled", "expected"),
    [
        ("development", "", True, True),
        ("staging", "", True, True),
        ("development", "production", True, False),
        ("unknown", "", True, False),
        ("production", "", True, False),
        ("staging", "", False, False),
    ],
)
def test_test_call_limit_bypass_is_explicit_and_never_production(
    monkeypatch, environment, app_environment, enabled, expected
):
    monkeypatch.setattr(settings, "ENV", environment)
    monkeypatch.setattr(settings, "APP_ENV", app_environment)
    monkeypatch.setattr(settings, "LOCAL_BYPASS_CALL_LIMITS", enabled)

    assert call_service._test_call_limit_bypass_enabled() is expected


class _FakeDB:
    def __init__(self, *results):
        self.results = list(results)
        self.added = []
        self.execute = AsyncMock(side_effect=self._execute)
        self.flush = AsyncMock(side_effect=self._assign_ids)
        self.commit = AsyncMock()
        self.refresh = AsyncMock()
        self.delete = AsyncMock(side_effect=lambda item: self.added.remove(item))
        self.rollback = AsyncMock()
        self.get = AsyncMock(return_value=None)

    async def _execute(self, stmt):
        sql = str(stmt)
        if "pg_try_advisory_xact_lock" in sql:
            return _result(True)
        if "calls.status IN" in sql and "SELECT calls.id" in sql:
            return _result(None)
        return self.results.pop(0)

    def add(self, value):
        self.added.append(value)

    async def _assign_ids(self):
        for value in self.added:
            if getattr(value, "id", None) is None:
                value.id = uuid.uuid4()


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar_one.return_value = value
    return result


class _ReservationStore:
    """Model transaction-owned advisory locks and committed call snapshots."""
    def __init__(self):
        self.calls = {}
        self.advisory_owner = None


class _DispatchDB(_FakeDB):
    def __init__(self, store, *results):
        super().__init__(*results)
        self.store = store
        self.commit = AsyncMock(side_effect=self._commit)
        self.rollback = AsyncMock(side_effect=self._rollback)
        self.get = AsyncMock(side_effect=lambda model, key: store.calls.get(key))

    async def _execute(self, stmt):
        sql = str(stmt)
        if "pg_try_advisory_xact_lock" in sql:
            if self.store.advisory_owner not in (None, self):
                return _result(False)
            self.store.advisory_owner = self
            # Give a competing coroutine a chance at this transaction boundary.
            await asyncio.sleep(0)
            return _result(True)
        if "calls.status IN" in sql and "SELECT calls.id" in sql:
            params = stmt.compile().params
            for call in self.store.calls.values():
                if call.direction != "outbound" or call.status not in call_service._ACTIVE_CALL_STATUSES:
                    continue
                if "calls.lead_id =" in sql and call.lead_id != params["lead_id_1"]:
                    continue
                if "calls.id !=" in sql and call.id == params["id_1"]:
                    continue
                return _result(call.id)
            return _result(None)
        return await super()._execute(stmt)

    async def _commit(self):
        from app.models.call import Call
        for item in self.added:
            if isinstance(item, Call):
                self.store.calls[item.id] = SimpleNamespace(
                    id=item.id, lead_id=item.lead_id, direction=item.direction, status=item.status,
                )
        await self._rollback()

    async def _rollback(self):
        if self.store.advisory_owner is self:
            self.store.advisory_owner = None


def _dispatch_scope(store, kind, provider="plivo"):
    tenant_id = uuid.uuid4()
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(attempt_count=0, last_call_id=None, last_call_at=None, calling_status="queued")
    job = SimpleNamespace(id=uuid.uuid4(), status="locked", error=None, attempt_number=1)
    tenant, rules = SimpleNamespace(is_active=True), SimpleNamespace(auto_call_enabled=True)
    results = [_result(None), _result(lead), _result(state), _result(tenant), _result(rules), _result(None)]
    db = _DispatchDB(store, *(results if kind == "direct" else []))

    async def dispatch():
        try:
            if kind == "direct":
                return await call_service.initiate_outbound_call(
                    db, tenant_id=tenant_id, lead_id=lead.id, to_number=lead.phone,
                    idempotency_key=f"concurrency-{job.id}",
                    telephony_provider_name=provider,
                )
            return await call_service.dispatch_call_job(
                db, job, tenant, rules, lead, state, provider, "https://voice.example.test",
            )
        except AppError as exc:
            await db.rollback()  # same transaction cleanup as the request dependency
            assert exc.code == "OUTBOUND_SLOT_BUSY"
            return None
    return dispatch, db, state, job


def _allow_fake_dispatch(monkeypatch):
    from app.eligibility.engine import EligibilityResult
    from app.services import audit_service
    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    monkeypatch.setattr(call_service, "evaluate_eligibility", lambda **kw: EligibilityResult(True, "OK", "CALL"))
    monkeypatch.setattr(audit_service, "record", AsyncMock())
    dial = AsyncMock(return_value=DialResult(provider_call_id="synthetic", status="queued", raw={}))
    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: SimpleNamespace(dial=dial))
    return dial


@pytest.mark.asyncio
@pytest.mark.parametrize("kinds", [("direct", "campaign"), ("campaign", "direct"),
                                  ("campaign", "campaign"), ("direct", "direct")])
async def test_concurrent_dispatches_start_exactly_one_provider_call(monkeypatch, global_guard_redis, kinds):
    dial = _allow_fake_dispatch(monkeypatch)
    store = _ReservationStore()
    scopes = [_dispatch_scope(store, kind) for kind in kinds]
    outcomes = await asyncio.gather(*(scope[0]() for scope in scopes))
    assert sum(call is not None for call in outcomes) == 1
    dial.assert_awaited_once()
    assert len(store.calls) == 1
    assert global_guard_redis.owner == str(next(iter(store.calls)))
    for kind, outcome, (_, db, state, job) in zip(kinds, outcomes, scopes):
        if outcome is None:
            assert state.attempt_count == 0 and state.last_call_id is None
            assert not any(getattr(item, "direction", None) == "outbound" for item in db.added)
            if kind == "campaign":
                assert job.status == "pending" and job.attempt_number == 1
                assert state.calling_status == "queued" and job.error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first_kind", ["direct", "campaign"])
async def test_expired_redis_lock_cannot_admit_call_while_previous_call_active(monkeypatch, global_guard_redis, first_kind):
    dial = _allow_fake_dispatch(monkeypatch)
    store = _ReservationStore()
    first = _dispatch_scope(store, first_kind)
    assert await first[0]() is not None
    global_guard_redis.owner = None  # simulate TTL expiry / Redis restart
    pending = _dispatch_scope(store, "campaign")
    assert await pending[0]() is None
    dial.assert_awaited_once()
    assert pending[2].attempt_count == 0 and pending[3].status == "pending"


@pytest.mark.asyncio
async def test_daily_automatic_cap_defers_job_without_attempt_or_provider_call(monkeypatch, global_guard_redis):
    from app.services import outbound_quota_service
    dial = _allow_fake_dispatch(monkeypatch)
    monkeypatch.setattr(outbound_quota_service, "reserve_outbound_attempt", AsyncMock(return_value=False))
    scope = _dispatch_scope(_ReservationStore(), "campaign")

    result = await scope[0]()

    assert result is None
    dial.assert_not_awaited()
    assert scope[2].attempt_count == 0
    assert scope[2].calling_status == "queued"
    assert scope[3].status == "pending"
    assert scope[3].attempt_number == 1
    assert scope[3].error == "daily_automatic_quota_deferred"
    assert scope[3].scheduled_at > datetime.now(timezone.utc)
    assert global_guard_redis.owner is None


@pytest.mark.asyncio
async def test_expiry_during_uncommitted_reservation_is_fenced(monkeypatch, global_guard_redis):
    _allow_fake_dispatch(monkeypatch)
    store = _ReservationStore()
    first, second = _DispatchDB(store), _DispatchDB(store)
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    assert await call_service._acquire_global_outbound_call_lock(first, first_id)
    global_guard_redis.owner = None
    assert not await call_service._acquire_global_outbound_call_lock(second, second_id)
    await first.rollback()
    assert await call_service._acquire_global_outbound_call_lock(second, second_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "canceled"])
async def test_terminal_and_duplicate_callbacks_release_only_their_owner(monkeypatch, global_guard_redis, status):
    dial = _allow_fake_dispatch(monkeypatch)
    store = _ReservationStore()
    first = _dispatch_scope(store, "direct")
    call = await first[0]()
    call.status, call.lead_id = status, None
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock(return_value=0))
    await call_service.reconcile_terminal_call_state(first[1], call)
    await first[1].commit()
    assert global_guard_redis.owner is None
    second = _dispatch_scope(store, "campaign")
    next_call = await second[0]()
    assert next_call is not None and dial.await_count == 2
    await call_service.reconcile_terminal_call_state(first[1], call)
    assert global_guard_redis.owner == str(next_call.id)


@pytest.mark.asyncio
async def test_redis_unavailable_fails_closed_before_provider_call(monkeypatch, global_guard_redis):
    dial = _allow_fake_dispatch(monkeypatch)
    monkeypatch.setattr(global_guard_redis, "set", AsyncMock(side_effect=ConnectionError("synthetic")))
    scope = _dispatch_scope(_ReservationStore(), "campaign")
    with pytest.raises(ConnectionError):
        await scope[0]()
    dial.assert_not_awaited()
    assert scope[2].attempt_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["direct", "campaign"])
async def test_provider_failure_releases_global_owner_without_redial(monkeypatch, global_guard_redis, kind):
    from app.providers.telephony.base import TelephonyProviderError
    dial = _allow_fake_dispatch(monkeypatch)
    dial.side_effect = TelephonyProviderError("synthetic provider rejection")
    scope = _dispatch_scope(_ReservationStore(), kind)
    if kind == "direct":
        # Direct API translates provider rejection to 502, not a busy-slot error.
        db, state = scope[1], scope[2]
        lead = db.results[1].scalar_one_or_none.return_value
        with pytest.raises(AppError) as exc:
            await call_service.initiate_outbound_call(
                db, tenant_id=lead.tenant_id, lead_id=lead.id, to_number=lead.phone,
                idempotency_key="provider-failure-lock-release",
            )
        assert exc.value.code == "OUTBOUND_DIAL_FAILED" and exc.value.status_code == 502
    else:
        call = await scope[0]()
        assert call.status == "failed" and scope[3].status == "failed"
    dial.assert_awaited_once()
    assert global_guard_redis.owner is None


@pytest.mark.asyncio
async def test_terminal_persistence_survives_redis_release_outage(monkeypatch):
    from app.core import redis as redis_module
    _allow_fake_dispatch(monkeypatch)
    monkeypatch.setattr(redis_module, "get_redis", lambda: SimpleNamespace(
        eval=AsyncMock(side_effect=ConnectionError("synthetic")),
    ))
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock(return_value=0))
    db = _DispatchDB(_ReservationStore())
    call = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), lead_id=None, status="completed")
    await call_service.finalize_call(db, call, status="completed", duration_seconds=1, end_reason="completed")
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_outbound_uses_only_plivo_provider(monkeypatch):
    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "ENV", "staging")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "LOCAL_BYPASS_CALL_LIMITS", True)
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(
        attempt_count=0, last_call_id=None, last_call_at=None,
        calling_status="not_called", do_not_call=False, eligible=True,
        callback_at=None, next_call_at=None,
    )
    tenant = SimpleNamespace(is_active=True)
    rules = SimpleNamespace(auto_call_enabled=True)
    db = _FakeDB(_result(None), _result(lead), _result(state), _result(tenant), _result(rules), _result(None))
    from app.eligibility.engine import EligibilityResult
    eligibility_arguments = {}

    def allow_eligibility(**kwargs):
        eligibility_arguments.update(kwargs)
        return EligibilityResult(True, "OK", "CALL")

    monkeypatch.setattr(call_service, "evaluate_eligibility", allow_eligibility)
    selected = []

    class FakePlivo:
        async def dial(self, **_kwargs):
            assert db.commit.await_count >= 2  # idempotency reservation and provider-boundary marker
            return DialResult(provider_call_id="synthetic-request-uuid", status="queued", raw={})

    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: selected.append(name) or FakePlivo())
    from app.services import audit_service
    monkeypatch.setattr(audit_service, "record", AsyncMock())

    call = await call_service.initiate_outbound_call(
        db, tenant_id=tenant_id, to_number=lead.phone, lead_id=lead_id,
        idempotency_key="direct-call-test-1",
    )

    assert selected == ["plivo"]
    assert call.telephony_provider == "plivo"
    assert call.status == "dialing"
    assert call.provider_call_id == "synthetic-request-uuid"
    assert eligibility_arguments["bypass_test_limits"] is True
    assert state.attempt_count == 1
    assert state.calling_status == "calling"


@pytest.mark.asyncio
async def test_direct_outbound_active_lock_testing_bypass_uses_non_indexed_idempotency_reservation(monkeypatch):
    """Explicit non-production bypass avoids the DB partial index without mutating stale jobs."""
    from app.eligibility.engine import EligibilityResult
    from app.models.enums import CallJobStatus

    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "LOCAL_BYPASS_CALL_LIMITS", False)
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)
    monkeypatch.setattr(settings, "BYPASS_CALLING_HOURS_FOR_TESTING", True)
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(
        attempt_count=0, last_call_id=None, last_call_at=None,
        calling_status="calling", do_not_call=False, eligible=True,
        callback_at=None, next_call_at=None,
    )
    existing_job = SimpleNamespace(id=uuid.uuid4(), status=CallJobStatus.DISPATCHED.value)
    tenant = SimpleNamespace(is_active=True)
    rules = SimpleNamespace(auto_call_enabled=True)
    db = _FakeDB(
        _result(None), _result(lead), _result(state), _result(tenant), _result(rules),
        _result(existing_job),
    )
    eligibility_arguments = {}

    def allow_eligibility(**kwargs):
        eligibility_arguments.update(kwargs)
        return EligibilityResult(True, "OK", "CALL")

    monkeypatch.setattr(call_service, "evaluate_eligibility", allow_eligibility)

    class FakePlivo:
        async def dial(self, **_kwargs):
            return DialResult(provider_call_id="synthetic-request-uuid", status="queued", raw={})

    monkeypatch.setattr(call_service, "get_telephony_provider", lambda _name: FakePlivo())
    from app.services import audit_service
    monkeypatch.setattr(audit_service, "record", AsyncMock())

    call = await call_service.initiate_outbound_call(
        db, tenant_id=tenant_id, to_number=lead.phone, lead_id=lead_id,
        idempotency_key="direct-call-testing-bypass-1",
    )

    reservation = next(item for item in db.added if getattr(item, "idempotency_key", None))
    assert eligibility_arguments["already_has_active_call_job"] is True
    assert reservation.status == CallJobStatus.TESTING_RESERVED.value
    assert reservation.status not in {
        CallJobStatus.PENDING.value,
        CallJobStatus.LOCKED.value,
        CallJobStatus.DISPATCHED.value,
    }
    assert existing_job.status == CallJobStatus.DISPATCHED.value
    assert call.status == "dialing"


@pytest.mark.asyncio
async def test_direct_outbound_reuses_existing_idempotency_reservation(monkeypatch):
    _enable_stream_configuration(monkeypatch)
    tenant_id = uuid.uuid4()
    call_id = uuid.uuid4()
    reservation = SimpleNamespace(reason=f"direct:{call_id}")
    existing_call = SimpleNamespace(id=call_id, tenant_id=tenant_id, status="dialing")
    db = _FakeDB(_result(reservation), _result(existing_call))
    provider_factory = MagicMock(side_effect=AssertionError("idempotent retry must not dial"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)

    result = await call_service.initiate_outbound_call(
        db,
        tenant_id=tenant_id,
        to_number="+15555550123",
        idempotency_key="direct-call-retry-1",
    )

    assert result is existing_call
    assert db.execute.await_count == 2
    provider_factory.assert_not_called()


@pytest.mark.asyncio
async def test_direct_outbound_reports_active_job_constraint_separately_from_idempotency(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from app.eligibility.engine import EligibilityResult

    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "LOCAL_BYPASS_CALL_LIMITS", False)
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    tenant_id = uuid.uuid4()
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(
        attempt_count=0, last_call_id=None, last_call_at=None,
        calling_status="not_called", do_not_call=False, eligible=True,
        callback_at=None, next_call_at=None,
    )
    tenant = SimpleNamespace(is_active=True)
    rules = SimpleNamespace(auto_call_enabled=True)
    driver_error = RuntimeError("synthetic asyncpg integrity error")
    driver_error.constraint_name = "uq_call_jobs_one_active_per_lead"
    driver_error.sqlstate = "23505"
    dbapi_wrapper = RuntimeError("synthetic SQLAlchemy DBAPI wrapper")
    dbapi_wrapper.__cause__ = driver_error
    db = _FakeDB(
        _result(None), _result(lead), _result(state), _result(tenant), _result(rules),
        _result(None), _result(None),
    )
    db.rollback = AsyncMock()
    db.commit.side_effect = IntegrityError("insert", {}, dbapi_wrapper)
    error_log = MagicMock()
    monkeypatch.setattr(call_service.logger, "error", error_log)
    monkeypatch.setattr(
        call_service,
        "evaluate_eligibility",
        lambda **_kwargs: EligibilityResult(True, "OK", "CALL"),
    )

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db,
            tenant_id=tenant_id,
            to_number=lead.phone,
            lead_id=lead.id,
            idempotency_key="brand-new-idempotency-key",
        )

    assert error.value.code == "CALL_NOT_ELIGIBLE"
    assert error.value.message == "The lead already has an active call job."
    db.rollback.assert_awaited_once()
    error_log.assert_called_once_with(
        "call_reservation_integrity_error",
        constraint_name="uq_call_jobs_one_active_per_lead",
        sqlstate="23505",
        db_error_type="RuntimeError",
    )


def test_integrity_constraint_metadata_traverses_database_driver_causes():
    from sqlalchemy.exc import IntegrityError

    driver_error = RuntimeError("synthetic database constraint exception")
    driver_error.constraint_name = "uq_call_job_tenant_idempotency"
    driver_error.sqlstate = "23505"
    wrapper = RuntimeError("synthetic dbapi wrapper")
    wrapper.__cause__ = driver_error
    error = IntegrityError("insert", {}, wrapper)

    assert call_service._integrity_constraint_name(error) == "uq_call_job_tenant_idempotency"
    assert call_service._integrity_sqlstate(error) == "23505"


@pytest.mark.asyncio
async def test_direct_outbound_checks_eligibility_before_provider_dial(monkeypatch):
    from app.eligibility.engine import EligibilityResult

    _enable_stream_configuration(monkeypatch)
    tenant_id = uuid.uuid4()
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(
        attempt_count=0, last_call_id=None, last_call_at=None,
        calling_status="not_called", do_not_call=True, eligible=False,
        callback_at=None, next_call_at=None,
    )
    db = _FakeDB(
        _result(None), _result(lead), _result(state),
        _result(SimpleNamespace(is_active=True)),
        _result(SimpleNamespace(auto_call_enabled=True)),
        _result(None),
    )
    monkeypatch.setattr(
        call_service,
        "evaluate_eligibility",
        lambda **kwargs: EligibilityResult(False, "DO_NOT_CALL", "BLOCKED"),
    )
    provider_factory = MagicMock(side_effect=AssertionError("ineligible calls must not dial"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db,
            tenant_id=tenant_id,
            to_number=lead.phone,
            idempotency_key="direct-call-dnc-1",
        )

    assert error.value.code == "CALL_NOT_ELIGIBLE"
    assert error.value.status_code == 409
    provider_factory.assert_not_called()
    assert not any(getattr(item, "idempotency_key", None) == "direct-call-dnc-1" for item in db.added)


@pytest.mark.asyncio
async def test_legacy_provider_configuration_fails_closed_before_direct_dial(monkeypatch):
    _enable_stream_configuration(monkeypatch, provider="generic_sip")
    db = MagicMock()
    db.execute = AsyncMock()
    provider_factory = MagicMock(side_effect=AssertionError("provider must not be constructed"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db, tenant_id=uuid.uuid4(), to_number="+15555550123", idempotency_key="key-1"
        )

    assert error.value.status_code == 503
    assert error.value.code == "OUTBOUND_PIPELINE_UNAVAILABLE"
    db.execute.assert_not_awaited()
    provider_factory.assert_not_called()


@pytest.mark.asyncio
async def test_mock_telephony_mode_cannot_create_a_fake_outbound_call(monkeypatch):
    _enable_stream_configuration(monkeypatch, provider="mock")
    db = MagicMock()
    db.execute = AsyncMock()
    provider_factory = MagicMock(side_effect=AssertionError("telephony provider must not be constructed"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db, tenant_id=uuid.uuid4(), to_number="+15555550123", idempotency_key="key-1"
        )

    assert error.value.status_code == 503
    assert "TELEPHONY_PROVIDER_MODE=plivo" in error.value.message
    db.execute.assert_not_awaited()
    provider_factory.assert_not_called()


def test_telephony_factory_registers_explicit_providers_without_fallback(monkeypatch):
    from app.providers.telephony import factory

    monkeypatch.setattr(settings, "ENV", "development")
    assert set(factory._REGISTRY) == {"plivo", "vobiz"}
    with pytest.raises(ValueError, match="Unsupported telephony provider"):
        factory.get_telephony_provider("generic_sip")


@pytest.mark.asyncio
async def test_disabled_pipecat_configuration_fails_closed_before_direct_dial(monkeypatch):
    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", False)
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db, tenant_id=uuid.uuid4(), to_number="+15555550123", idempotency_key="key-1"
        )

    assert error.value.status_code == 503
    assert "streaming is disabled" in error.value.message
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_live_inference_adapter_fails_before_plivo_dial(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(
        stream_module,
        "validate_stream_adapter_configuration",
        MagicMock(side_effect=ImportError("synthetic unavailable adapter")),
    )
    db = MagicMock()
    db.execute = AsyncMock()
    provider_factory = MagicMock(side_effect=AssertionError("pipeline must validate before Plivo"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db, tenant_id=uuid.uuid4(), to_number="+15555550123", idempotency_key="adapter-missing-1"
        )

    assert error.value.status_code == 503
    assert "adapter factories must be importable" in error.value.message
    db.execute.assert_not_awaited()
    provider_factory.assert_not_called()


@pytest.mark.asyncio
async def test_plivo_request_failure_persists_failed_call_without_retry_or_fallback(monkeypatch):
    from app.providers.telephony.base import TelephonyProviderError

    _enable_stream_configuration(monkeypatch)
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, phone="+15555550123", normalized_phone=None)
    state = SimpleNamespace(attempt_count=0, last_call_id=None, last_call_at=None, calling_status="not_called")
    tenant = SimpleNamespace(is_active=True)
    rules = SimpleNamespace(auto_call_enabled=True)
    db = _FakeDB(_result(None), _result(lead), _result(state), _result(tenant), _result(rules), _result(None))
    from app.eligibility.engine import EligibilityResult
    monkeypatch.setattr(call_service, "evaluate_eligibility", lambda **_kwargs: EligibilityResult(True, "OK", "CALL"))
    dial_calls = []

    class FailingPlivo:
        async def dial(self, **_kwargs):
            dial_calls.append("plivo")
            raise TelephonyProviderError("synthetic provider failure")

    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: FailingPlivo() if name == "plivo" else None)

    with pytest.raises(AppError) as error:
        await call_service.initiate_outbound_call(
            db, tenant_id=tenant_id, to_number=lead.phone, lead_id=lead_id,
            idempotency_key="direct-call-failed-1",
        )

    calls = [item for item in db.added if getattr(item, "direction", None) == "outbound"]
    assert error.value.status_code == 502
    assert dial_calls == ["plivo"]
    assert len(calls) == 1
    assert calls[0].status == "failed"
    assert calls[0].telephony_provider == "plivo"
    # Provider rejection is still a dial attempt and consumes retry/cap budget.
    assert state.calling_status == "not_called"
    assert state.attempt_count == 1
    assert db.commit.await_count == 3


@pytest.mark.asyncio
async def test_scheduled_legacy_selection_fails_without_creating_call_or_dialing(monkeypatch):
    from app.eligibility.engine import EligibilityResult

    _enable_stream_configuration(monkeypatch, provider="generic_sip")
    monkeypatch.setattr(
        call_service,
        "evaluate_eligibility",
        lambda **_kwargs: EligibilityResult(eligible=True, reason="ELIGIBLE", next_action="CALL"),
    )
    provider_factory = MagicMock(side_effect=AssertionError("legacy provider selected"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider_factory)
    job = SimpleNamespace(id=uuid.uuid4(), status="pending", error=None, attempt_number=1)
    state = SimpleNamespace(calling_status="queued")
    db = _FakeDB()

    result = await call_service.dispatch_call_job(
        db,
        job,
        tenant=SimpleNamespace(),
        rules=SimpleNamespace(),
        lead=SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), phone="+15555550123"),
        call_state=state,
        telephony_provider_name="generic_sip",
        webhook_base_url="https://voice.example.test",
    )

    assert result is None
    assert job.status == "failed"
    assert "TELEPHONY_PROVIDER_MODE=plivo" in job.error
    assert state.calling_status == "not_called"
    assert db.added == []
    db.commit.assert_awaited_once()
    provider_factory.assert_not_called()


@pytest.mark.asyncio
async def test_scheduled_call_routes_to_plivo_even_if_called_with_legacy_provider(monkeypatch):
    from app.eligibility.engine import EligibilityResult

    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "LOCAL_BYPASS_AUTO_OUTBOUND_DAILY_LIMIT", True)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    from app.services import outbound_quota_service
    monkeypatch.setattr(
        outbound_quota_service,
        "reserve_daily_attempt",
        AsyncMock(side_effect=AssertionError("testing bypass must skip only the automatic daily quota")),
    )
    monkeypatch.setattr(
        call_service,
        "evaluate_eligibility",
        lambda **_kwargs: EligibilityResult(eligible=True, reason="ELIGIBLE", next_action="CALL"),
    )
    selected = []

    class FakePlivo:
        async def dial(self, **kwargs):
            assert "/webhooks/telephony/plivo/" in kwargs["webhook_url"]
            return DialResult(provider_call_id="synthetic-request-uuid", status="queued", raw={})

    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: selected.append(name) or FakePlivo())
    from app.services import audit_service
    monkeypatch.setattr(audit_service, "record", AsyncMock())
    job = SimpleNamespace(id=uuid.uuid4(), status="pending", error=None, attempt_number=1)
    state = SimpleNamespace(calling_status="queued", attempt_count=0, last_call_id=None, last_call_at=None)
    db = _FakeDB()

    call = await call_service.dispatch_call_job(
        db,
        job,
        tenant=SimpleNamespace(),
        rules=SimpleNamespace(),
        lead=SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), phone="+15555550123", normalized_phone=None),
        call_state=state,
        telephony_provider_name="plivo",
        webhook_base_url="https://voice.example.test",
    )

    assert selected == ["plivo"]
    assert call.telephony_provider == "plivo"
    assert job.status == "dispatched"
    assert state.calling_status == "calling"
    assert state.attempt_count == 1


def test_outbound_readiness_ignores_no_legacy_mode_and_requires_explicit_plivo():
    assert call_service._outbound_pipeline_blocker("generic_sip")
    assert call_service._outbound_pipeline_blocker("exotel")


def test_ngrok_free_https_origin_is_valid_for_plivo_streaming(monkeypatch):
    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://washtub-enigmatic-stadium.ngrok-free.dev")

    assert call_service._outbound_pipeline_blocker("plivo") is None


def test_invalid_backend_origin_logs_only_safe_url_parts(monkeypatch):
    _enable_stream_configuration(monkeypatch)
    monkeypatch.setattr(settings, "BACKEND_URL", "BACKEND_URL=https://voice.example.test")
    log_error = MagicMock()
    monkeypatch.setattr(call_service.logger, "error", log_error)

    assert call_service._outbound_pipeline_blocker("plivo") == (
        "Plivo streaming requires BACKEND_URL to be a public HTTPS origin."
    )

    log_error.assert_called_once()
    event, details = log_error.call_args.args[0], log_error.call_args.kwargs
    assert event == "outbound_callback_origin_invalid"
    assert details["source"] == "settings.BACKEND_URL"
    assert details["hostname"] is None
    assert "BACKEND_URL=https" not in str(details)

