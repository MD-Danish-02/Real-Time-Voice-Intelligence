"""Offline tests for call-job lease recovery and callback dispatch."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid
from datetime import datetime, timezone

import pytest

from app.api.v1 import plivo as plivo_routes
from app.models.enums import CallStatus
from app.workers import tasks


@pytest.fixture(autouse=True)
def _offline_lock_store(monkeypatch):
    from app.core import redis as redis_module
    monkeypatch.setattr(redis_module, "get_redis", lambda: SimpleNamespace(eval=AsyncMock(return_value=1)))


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        assert isinstance(self.value, list)
        return self.value


class _Session:
    def __init__(self, rows):
        self.rows = list(rows) if isinstance(rows, list) else [rows]
        self.commit = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _statement):
        return _Result(self.rows.pop(0))


@pytest.mark.parametrize(
    ("marker", "retryable", "expected_status"),
    [
        (None, True, "pending"),
        (None, True, "testing_pending"),
        (None, False, "failed"),
        (tasks.DIAL_REQUEST_STARTED, True, "dispatched"),
    ],
)
def test_dial_job_error_releases_lease_without_redialing_after_provider_boundary(
    monkeypatch, marker, retryable, expected_status
):
    row = SimpleNamespace(
        status="testing_locked" if expected_status == "testing_pending" else "locked",
        error=marker,
        reason=f"direct:{uuid.uuid4()}", tenant_id=uuid.uuid4(),
    )
    session = _Session([row, None] if marker else [row])
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: session)

    safe_to_retry = asyncio.run(tasks._release_dial_job_after_error(
        str(uuid.uuid4()), retryable=retryable, error_type="SyntheticError"
    ))

    assert row.status == expected_status
    if marker is None:
        assert "SyntheticError" in row.error
    else:
        assert "Automatic redial is disabled." in row.error
        assert safe_to_retry is False
    session.commit.assert_awaited_once()


def test_expired_direct_reservation_before_provider_request_fails_call_and_releases_state():
    call_id = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), lead_id=uuid.uuid4(),
        reason=f"direct:{call_id}", status="locked", error=None,
    )
    call = SimpleNamespace(id=call_id, tenant_id=job.tenant_id, lead_id=job.lead_id, status="queued", end_reason=None)
    state = SimpleNamespace(calling_status="calling", last_call_id=call_id, last_call_result=None)
    db = _Session([call, [], [], state, None, None])

    asyncio.run(tasks._expire_direct_dial_reservation(db, job))

    assert job.status == "failed"
    assert call.status == "failed"
    assert state.calling_status == "called"
    db.commit.assert_awaited_once()


def test_expired_direct_reservation_after_provider_boundary_is_not_redialed():
    job = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), lead_id=uuid.uuid4(),
        reason=f"direct:{uuid.uuid4()}", status="locked", error=tasks.DIAL_REQUEST_STARTED,
    )
    db = _Session([None])  # reservation persisted, but no matching Call was found

    asyncio.run(tasks._expire_direct_dial_reservation(db, job))

    assert job.status == "dispatched"
    assert "awaiting provider status reconciliation" in job.error
    assert "Automatic redial is disabled." in job.error
    db.commit.assert_awaited_once()


def test_dial_task_has_explicit_retry_policy_and_expiring_lease(monkeypatch):
    from app.core.config import settings
    from app.models.scheduling import CallJob

    assert tasks.dial_call.max_retries == 3
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", False)
    statement = tasks.select(CallJob.id).where(
        tasks._call_job_claimable_filter(CallJob, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    )
    sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower()
    assert "pending" in sql
    assert "locked" in sql
    assert "testing_pending" not in sql
    assert tasks.CALL_JOB_LOCK_LEASE_SECONDS >= 60

    monkeypatch.setattr(settings, "BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING", True)
    testing_statement = tasks.select(CallJob.id).where(
        tasks._call_job_claimable_filter(
            CallJob,
            __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
    )
    testing_sql = str(testing_statement.compile(compile_kwargs={"literal_binds": True})).lower()
    assert "testing_pending" in testing_sql
    assert "testing_locked" in testing_sql


@pytest.mark.asyncio
async def test_completed_plivo_status_callback_enqueues_post_call_processing(monkeypatch):
    call_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id,
        tenant_id=uuid.uuid4(),
        telephony_provider="plivo",
        status=CallStatus.IN_PROGRESS.value,
    )
    call_result = MagicMock()
    call_result.scalar_one_or_none.return_value = call
    job = SimpleNamespace(status="dispatched", error="dial_request_started")
    db = MagicMock()
    db.execute = AsyncMock(return_value=call_result)
    db.commit = AsyncMock()
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))

    from app.services import call_service
    async def finalize(_db, current_call, *, status, **_kwargs):
        current_call.status = status
        job.status = "completed"
        job.error = None
    finalize_mock = AsyncMock(side_effect=finalize)
    monkeypatch.setattr(call_service, "finalize_call", finalize_mock)
    enqueue_ready = AsyncMock(return_value=True)
    monkeypatch.setattr(plivo_routes, "_enqueue_plivo_post_call_if_ready", enqueue_ready)

    body = b"CallStatus=completed&Duration=14"

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    from starlette.requests import Request
    path = f"/api/v1/plivo/status/{call_id}"
    request = Request({
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"sig=synthetic",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https",
        "server": ("voice.example.test", 443),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }, receive)

    response = await plivo_routes.plivo_status_callback(str(call_id), request, db)

    assert response == {"ok": True}
    finalize_mock.assert_awaited_once()
    assert call.status == CallStatus.COMPLETED.value
    assert job.status == "completed" and job.error is None
    db.commit.assert_awaited_once()
    enqueue_ready.assert_awaited_once_with(call_id)


@pytest.mark.asyncio
async def test_duplicate_terminal_status_callback_repairs_state_and_closes_direct_job(monkeypatch):
    call_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id,
        tenant_id=tenant_id,
        lead_id=lead_id,
        telephony_provider="plivo",
        status=CallStatus.FAILED.value,
    )
    state = SimpleNamespace(calling_status="calling", last_call_result=None)
    job = SimpleNamespace(
        reason=f"direct:{call_id}", status="dispatched", error="dial_request_started"
    )
    call_result = MagicMock()
    call_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=call_result)
    db.commit = AsyncMock()
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    from app.services import call_service

    async def reconcile(_db, current_call):
        assert current_call is call
        state.calling_status = "called"
        state.last_call_result = call.status
        job.status = "completed"
        job.error = None

    reconcile_mock = AsyncMock(side_effect=reconcile)
    monkeypatch.setattr(call_service, "reconcile_terminal_call_state", reconcile_mock)

    body = b"CallStatus=failed"

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    from starlette.requests import Request
    path = f"/api/v1/plivo/status/{call_id}"
    request = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "path": path,
        "raw_path": path.encode(), "query_string": b"sig=synthetic",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https", "server": ("voice.example.test", 443),
        "client": ("127.0.0.1", 12345), "root_path": "",
    }, receive)

    response = await plivo_routes.plivo_status_callback(str(call_id), request, db)

    assert response == {"ok": True}
    reconcile_mock.assert_awaited_once_with(db, call)
    assert call.status == CallStatus.FAILED.value
    assert state.calling_status == "called"
    assert state.last_call_result == CallStatus.FAILED.value
    assert job.status == "completed" and job.error is None
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_nonterminal_status_callback_does_not_clear_active_lead_state(monkeypatch):
    call_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id, tenant_id=uuid.uuid4(), telephony_provider="plivo",
        status=CallStatus.DIALING.value,
    )
    state = SimpleNamespace(calling_status="calling")
    call_result = MagicMock()
    call_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=call_result)
    db.commit = AsyncMock()
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))

    body = b"CallStatus=in-progress"

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    from starlette.requests import Request
    path = f"/api/v1/plivo/status/{call_id}"
    request = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "path": path,
        "raw_path": path.encode(), "query_string": b"sig=synthetic",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https", "server": ("voice.example.test", 443),
        "client": ("127.0.0.1", 12345), "root_path": "",
    }, receive)

    response = await plivo_routes.plivo_status_callback(str(call_id), request, db)

    assert response == {"ok": True}
    assert call.status == CallStatus.IN_PROGRESS.value
    assert state.calling_status == "calling"
    db.execute.assert_awaited_once()


def test_terminal_call_state_reconciliation_is_idempotent(monkeypatch):
    from app.services import call_service

    call = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), lead_id=uuid.uuid4(),
        status=CallStatus.FAILED.value,
    )
    state = SimpleNamespace(calling_status="calling", last_call_result=None, last_call_id=None)
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock(return_value=0))

    changed = asyncio.run(call_service.reconcile_terminal_call_state(
        _Session([None, None]), call, call_state=state
    ))

    assert changed is True
    assert state.calling_status == "called"
    assert state.last_call_result == CallStatus.FAILED.value

    changed_again = asyncio.run(call_service.reconcile_terminal_call_state(
        _Session([None, None]), call, call_state=state
    ))
    assert changed_again is False


def test_active_call_is_not_reconciled_as_terminal():
    from app.services.call_service import reconcile_terminal_call_state

    call = SimpleNamespace(lead_id=uuid.uuid4(), status=CallStatus.IN_PROGRESS.value)
    state = SimpleNamespace(calling_status="calling", last_call_result=None)
    db = _Session(state)

    changed = asyncio.run(reconcile_terminal_call_state(db, call))

    assert changed is False
    assert state.calling_status == "calling"
    assert state.last_call_result is None
    assert db.commit.await_count == 0


def test_terminal_callback_does_not_clear_a_different_active_call(monkeypatch):
    from app.services import call_service

    call_id = uuid.uuid4()
    call = SimpleNamespace(id=call_id, lead_id=uuid.uuid4(), status=CallStatus.FAILED.value)
    state = SimpleNamespace(calling_status="calling", last_call_result=None, last_call_id=call_id)
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock(return_value=0))
    db = _Session([uuid.uuid4()])  # another live Call row for the same lead

    changed = asyncio.run(call_service.reconcile_terminal_call_state(db, call, call_state=state))

    assert changed is False
    assert state.calling_status == "calling"
    assert state.last_call_result is None


def test_terminal_reconciliation_closes_only_jobs_linked_to_the_call():
    from app.services.call_service import _close_linked_call_jobs

    call_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    job_id = uuid.uuid4()
    call = SimpleNamespace(id=call_id, tenant_id=tenant_id, lead_id=lead_id)
    linked_job = SimpleNamespace(
        status="dispatched", error="dial_request_started", tenant_id=tenant_id, lead_id=lead_id
    )
    event_result = MagicMock()
    event_result.scalars.return_value.all.return_value = ['{"job_id":"%s"}' % job_id]
    jobs_result = MagicMock()
    jobs_result.scalars.return_value.all.return_value = [linked_job]
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[event_result, jobs_result])

    count = asyncio.run(_close_linked_call_jobs(db, call))

    assert count == 1
    assert linked_job.status == "completed"
    assert linked_job.error is None


def test_stale_calling_state_is_reconciled_from_terminal_latest_call(monkeypatch):
    from app.services import call_service

    call_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id,
        lead_id=lead_id,
        tenant_id=tenant_id,
        status=CallStatus.NO_ANSWER.value,
    )
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id)
    state = SimpleNamespace(
        calling_status="calling", last_call_id=call_id, last_call_result=None
    )
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock(return_value=1))
    db = _Session([call, None, None])  # target call, no other active Call, no other active job

    reconciled = asyncio.run(call_service.reconcile_stale_call_state(db, lead, state))

    assert reconciled is True
    assert state.calling_status == "called"
    assert state.last_call_result == CallStatus.NO_ANSWER.value
    db.commit.assert_awaited_once()


def test_stale_reconciliation_keeps_a_live_latest_call_active(monkeypatch):
    from app.services import call_service

    call_id = uuid.uuid4()
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4())
    state = SimpleNamespace(calling_status="calling", last_call_id=call_id)
    active_call = SimpleNamespace(id=call_id, status=CallStatus.IN_PROGRESS.value,
                                  updated_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc))
    monkeypatch.setattr(call_service, "_close_linked_call_jobs", AsyncMock())
    db = _Session([active_call])

    reconciled = asyncio.run(call_service.reconcile_stale_call_state(db, lead, state))

    assert reconciled is False
    assert state.calling_status == "calling"
    assert db.commit.await_count == 0
