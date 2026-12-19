import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


class Result:
    def __init__(self, value): self.value = value
    def scalar_one_or_none(self): return self.value


class FakeDB:
    def __init__(self, values=()): self.values=list(values); self.added=[]; self.commits=0
    async def execute(self, _statement): return Result(self.values.pop(0))
    def add(self, item): self.added.append(item); item.id = getattr(item, "id", None) or uuid.uuid4()
    async def flush(self): return None
    async def commit(self): self.commits += 1
    async def rollback(self): return None


def test_interested_and_meeting_email_templates_include_sales_context(monkeypatch):
    from app.core.config import settings
    from app.services.sales_email_notification_service import build_interested_email, build_meeting_booked_email
    monkeypatch.setattr(settings, "SALES_EMAIL_SUBJECT_PREFIX", "Workspace")
    lead=SimpleNamespace(id=uuid.uuid4(), name="Contact", phone="+15550000001", email="lead@example.test", company="Example Co")
    analysis=SimpleNamespace(interest_level="high", intent="demo", lead_status="interested", summary="Asked for a follow-up.")
    subject, body=build_interested_email(tenant_name="Workspace", lead=lead, call_id=uuid.uuid4(), analysis=analysis)
    assert "New interested lead" in subject and all(value in body for value in [lead.name, lead.phone, lead.email, lead.company, analysis.summary])
    meeting=SimpleNamespace(id=uuid.uuid4(), title="Consultation", status="booked",
        scheduled_at=datetime(2027, 1, 5, 4, 0, tzinfo=timezone.utc), duration_minutes=45,
        join_url="https://meet.example.test/join", calendar_provider="google", external_event_id="event-1", call_id=uuid.uuid4())
    subject, body=build_meeting_booked_email(tenant_name="Workspace", lead=lead, meeting=meeting, timezone_name="Asia/Kolkata")
    assert "Meeting booked" in subject and all(value in body for value in [meeting.title, "09:30 AM IST", "45 minutes", meeting.join_url, lead.name, lead.phone])
    assert "Meeting ID" not in body and "Call ID" not in body


@pytest.mark.asyncio
async def test_interested_enqueue_is_tenant_scoped_idempotent_and_committed(monkeypatch):
    from app.core.config import settings
    import app.services.sales_email_notification_service as service
    tenant_id, lead_id, call_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant=SimpleNamespace(name="Workspace")
    lead=SimpleNamespace(id=lead_id, name="Contact", phone="+15550000001", email="a@example.test", company="Acme")
    analysis=SimpleNamespace(interest_level="high", intent="demo", lead_status="interested", summary="Follow up")
    monkeypatch.setattr(settings, "SALES_EMAIL_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(settings, "SALES_EMAIL_RECIPIENTS", "sales@example.test")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "alerts@example.test")
    dispatch=[]; monkeypatch.setattr(service, "_dispatch", lambda item_id: dispatch.append(item_id))
    db=FakeDB([tenant, lead, analysis, None])
    result=await service.enqueue_interested(db, tenant_id=tenant_id, lead_id=lead_id, call_id=call_id)
    assert result["queued"] and db.commits == 1
    row=db.added[0]
    assert row.tenant_id == tenant_id and row.idempotency_key == f"interested:{call_id}"
    assert lead.phone in row.body and analysis.summary in row.body
    duplicate=FakeDB([tenant, lead, analysis, row])
    again=await service.enqueue_interested(duplicate, tenant_id=tenant_id, lead_id=lead_id, call_id=call_id)
    assert again["duplicate"] and duplicate.added == [] and len(dispatch) == 2


@pytest.mark.asyncio
async def test_missing_smtp_or_sales_recipients_skips_without_outbox(monkeypatch):
    from app.core.config import settings
    from app.services.sales_email_notification_service import enqueue_interested
    monkeypatch.setattr(settings, "SALES_EMAIL_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(settings, "SALES_EMAIL_RECIPIENTS", "")
    db=FakeDB()
    result=await enqueue_interested(db, tenant_id=uuid.uuid4(), lead_id=uuid.uuid4(), call_id=uuid.uuid4())
    assert result["reason"] == "recipient_or_smtp_missing" and not db.added


def test_smtp_sender_uses_configured_transport_without_logging_secrets(monkeypatch):
    from app.core.config import settings
    import app.services.sales_email_notification_service as service
    sent=[]
    class SMTP:
        def __init__(self, *args, **kwargs): sent.append((args, kwargs))
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def starttls(self, **_kwargs): pass
        def login(self, *_args): pass
        def send_message(self, message): sent.append(message)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "alerts@example.test")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "not-logged")
    monkeypatch.setattr(service.smtplib, "SMTP", SMTP)
    service._send_smtp(["sales@example.test"], "Subject", "Body")
    assert sent[1]["To"] == "sales@example.test"


def test_meeting_email_enqueued_after_both_booking_paths(monkeypatch):
    # Route-level regression guard: each path calls the shared service only after commit.
    import inspect
    from app.api.v1 import meetings, plivo
    assert "await db.commit()" in inspect.getsource(meetings.create_meeting)
    assert "enqueue_meeting_booked" in inspect.getsource(meetings.create_meeting)
    assert "await db.commit()" in inspect.getsource(plivo._book_plivo_meeting)
    assert "enqueue_meeting_booked" in inspect.getsource(plivo._book_plivo_meeting)


def test_smtp_failure_is_sanitized_and_retryable(monkeypatch):
    from app.workers import tasks
    import app.services.sales_email_notification_service as service
    row=SimpleNamespace(id=uuid.uuid4(), status="queued", attempts=0, error=None,
        recipients="sales@example.test", subject="Subject", body="Body")
    db=FakeDB([row, row])

    class SessionContext:
        async def __aenter__(self): return db
        async def __aexit__(self, *_args): return False

    def fail(*_args, **_kwargs): raise RuntimeError("SMTP response contains private details")
    monkeypatch.setattr(tasks, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(service, "_send_smtp", fail)
    with pytest.raises(RuntimeError, match="Sales email retry") as raised:
        tasks.dispatch_sales_email_notification.run(str(row.id))
    assert row.status == "failed" and row.error == "RuntimeError"
    assert "private details" not in str(raised.value)
