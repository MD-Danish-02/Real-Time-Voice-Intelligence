"""Worker tasks executed eagerly against the real test Postgres/Redis (sync tests: tasks use asyncio.run)."""
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.core.config import settings
from app.main import app
from app.workers.celery_app import celery_app
import pytest


@pytest.fixture(autouse=True)
def _eager_celery(monkeypatch):
    from app.core import config as config_module
    from app.events import bus
    from app.services import eligibility_service

    class FakeRedis:
        async def set(self, *args, **kwargs):
            return True

        async def delete(self, *args, **kwargs):
            return 1

        async def publish(self, *args, **kwargs):
            return 1

    fake_redis = FakeRedis()
    monkeypatch.setattr(eligibility_service, "_get_redis", lambda: fake_redis)
    monkeypatch.setattr(bus, "_r", lambda: fake_redis)
    monkeypatch.setattr(config_module.settings, "TELEPHONY_PROVIDER_MODE", "mock")
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager = False
    celery_app.conf.task_eager_propagates = False


def _signup(c):
    r = c.post("/api/v1/auth/signup", json={"company_name": "Worker Co", "full_name": "W W",
                                            "email": f"{uuid.uuid4().hex[:6]}@example.com", "password": "Sup3rSecret!"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_global_queue_dispatches_only_one_due_job_per_tick(monkeypatch):
    """Offline scheduler regression: no DB, Redis, Celery broker or provider."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.workers import tasks

    job_id = uuid.uuid4()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [job_id]
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(tasks, "_run", asyncio.run)
    enqueue = MagicMock()
    monkeypatch.setattr(tasks.dial_call, "delay", enqueue)

    tasks.dispatch_due_call_jobs.run()

    enqueue.assert_called_once_with(str(job_id))
    query = session.execute.await_args.args[0]
    assert query._limit_clause.value == 1
    assert [str(column) for column in query._order_by_clauses] == [
        "call_jobs.priority", "call_jobs.scheduled_at", "call_jobs.id",
    ]
    session.commit.assert_not_called()  # scheduling alone cannot consume attempts or claim jobs


def test_global_queue_duplicate_worker_delivery_cannot_reclaim_dispatched_job(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.workers import tasks
    from app.services import call_service

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None  # already claimed/dispatched
    session.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(tasks, "_run", asyncio.run)
    dispatch = AsyncMock()
    monkeypatch.setattr(call_service, "dispatch_call_job", dispatch)

    tasks.dial_call.run(str(uuid.uuid4()))

    dispatch.assert_not_awaited()
    session.commit.assert_not_called()
    query = session.execute.await_args.args[0]
    assert query._for_update_arg.skip_locked is True


def test_file_import_reconciliation_skips_unsupported_crm_provider(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from app.workers import tasks
    from app.services import crm_service

    connection = SimpleNamespace(provider="file_import", tenant_id=uuid.uuid4())
    result = MagicMock()
    result.scalar_one.return_value = connection
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.execute = AsyncMock(return_value=result)
    run_sync = AsyncMock(side_effect=AssertionError("local imports must not run CRM sync"))
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(tasks, "_run", asyncio.run)
    monkeypatch.setattr(crm_service, "run_sync_job", run_sync)

    tasks.run_crm_sync.run(str(connection.tenant_id), str(uuid.uuid4()), "reconciliation")

    run_sync.assert_not_awaited()


def test_sync_creates_leads_and_automation_queues_calls_then_dispatch_dials(monkeypatch):
    from app.workers.tasks import dial_call, dispatch_due_call_jobs, run_crm_sync
    from app.services import call_service
    from app.providers.telephony.base import DialResult
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    # Integration data is isolated by conftest; telephony remains fake.
    dial = AsyncMock(return_value=DialResult(provider_call_id="synthetic", status="queued", raw={}))
    monkeypatch.setattr(call_service, "_outbound_pipeline_blocker", lambda *args: None)
    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: SimpleNamespace(dial=dial))
    with TestClient(app) as c:
        h = _signup(c)
        c.put("/api/v1/tenants/business-rules", headers=h, json={
            "calling_hours_start": "00:00:00", "calling_hours_end": "23:59:59", "calling_days_mask": 127})
        assert c.post("/api/v1/crm/connect", headers=h, json={"provider": "mock"}).status_code == 200
        conn = c.get("/api/v1/crm/connections", headers=h).json()[0]
        tenant = c.get("/api/v1/tenants/me", headers=h).json()["id"]
        run_crm_sync.delay(tenant, conn["id"], "initial")            # sync -> lead.created automation -> queue
        assert c.get("/api/v1/leads", headers=h).json()["total"] == 4
        eng = create_engine(settings.DATABASE_URL)
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs where status='pending'")).scalar() == 4
            assert db.execute(text("select count(*) from automation_run_logs where trigger_event='lead.created' and success=true")).scalar() == 4
        run_crm_sync.delay(tenant, conn["id"], "reconciliation")     # re-sync must not queue duplicates
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs")).scalar() == 4
            assert db.execute(text("select count(*) from automation_run_logs where trigger_event='lead.created'")).scalar() == 4
        dispatch_due_call_jobs.delay()                                # -> dial_call per job (mock telephony)
        calls = c.get("/api/v1/calls", headers=h).json()
        assert calls["total"] == 1 and calls["items"][0]["status"] == "dialing"
        dial.assert_awaited_once()
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs where status='dispatched'")).scalar() == 1
            assert db.execute(text("select count(*) from call_jobs where status='pending'")).scalar() == 3
            assert db.execute(text("select count(*) from lead_call_state where attempt_count=0")).scalar() == 3
        dispatch_due_call_jobs.delay()  # active provider call keeps every remaining lead pending
        assert c.get("/api/v1/calls", headers=h).json()["total"] == 1
        dial.assert_awaited_once()
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs where status='pending'")).scalar() == 3


def test_due_callback_is_requeued_via_eligibility():
    from datetime import datetime, timedelta, timezone
    from app.workers.tasks import enqueue_due_callbacks, run_crm_sync
    with TestClient(app) as c:
        h = _signup(c)
        c.put("/api/v1/tenants/business-rules", headers=h, json={
            "calling_hours_start": "00:00:00", "calling_hours_end": "23:59:59", "calling_days_mask": 127,
            "auto_call_enabled": False})
        c.post("/api/v1/crm/connect", headers=h, json={"provider": "mock"})
        conn = c.get("/api/v1/crm/connections", headers=h).json()[0]
        run_crm_sync.delay(c.get("/api/v1/tenants/me", headers=h).json()["id"], conn["id"], "initial")
        lead = c.get("/api/v1/leads", headers=h).json()["items"][0]["id"]
        eng = create_engine(settings.DATABASE_URL)
        with eng.begin() as db:
            db.execute(text("insert into callbacks (id, tenant_id, lead_id, callback_at, timezone, status) "
                            "select gen_random_uuid(), tenant_id, id, :t, 'Asia/Kolkata', 'scheduled' from leads where id=:l"),
                       {"t": datetime.now(timezone.utc) - timedelta(minutes=1), "l": lead})
        c.put("/api/v1/tenants/business-rules", headers=h, json={"auto_call_enabled": True})
        enqueue_due_callbacks.delay()
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs where lead_id=:l"), {"l": lead}).scalar() == 1
            assert db.execute(text("select status from callbacks")).scalar() == "completed"


def test_webhook_detected_new_lead_is_queued_for_calling_exactly_once():
    import hashlib, hmac, json
    from app.workers.tasks import process_crm_event
    with TestClient(app) as c:
        h = _signup(c)
        c.put("/api/v1/tenants/business-rules", headers=h, json={"calling_hours_start": "00:00:00", "calling_hours_end": "23:59:59", "calling_days_mask": 127})
        c.post("/api/v1/crm/connect", headers=h, json={"provider": "mock"})
        cid = c.get("/api/v1/crm/connections", headers=h).json()[0]["id"]
        eng = create_engine(settings.DATABASE_URL)
        with eng.begin() as db:
            db.execute(text("update crm_connections set webhook_secret='whsec' where id=:i"), {"i": cid})
        body = json.dumps({"event_id": "evt-new-1", "id": "mock-1001"}).encode()
        sig = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
        r = c.post(f"/api/v1/webhooks/crm/mock/{cid}", content=body, headers={"x-mock-signature": sig})
        assert r.status_code == 202          # persisted + acknowledged; (eager celery cannot nest asyncio.run inside the app loop)
        with eng.begin() as db:
            event_id = db.execute(text("select id from crm_events")).scalar()
        process_crm_event.delay(str(event_id))  # what the worker does
        assert c.get("/api/v1/leads", headers=h).json()["total"] == 1
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs")).scalar() == 1
            assert db.execute(text("select status from crm_events")).scalar() == "processed"
        c.post(f"/api/v1/webhooks/crm/mock/{cid}", content=body, headers={"x-mock-signature": sig})  # duplicate delivery
        with eng.begin() as db:
            assert db.execute(text("select count(*) from call_jobs")).scalar() == 1
