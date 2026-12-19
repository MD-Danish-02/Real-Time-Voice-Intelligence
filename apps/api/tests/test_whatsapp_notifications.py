import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _FakeDB:
    def __init__(self, values):
        self.values = list(values)
        self.added = []
        self.commits = 0

    async def execute(self, _statement):
        return _Result(self.values.pop(0))

    def add(self, value):
        self.added.append(value)
        if getattr(value, "id", None) is None:
            value.id = uuid.uuid4()

    async def flush(self):
        for value in self.added:
            if getattr(value, "id", None) is None:
                value.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def refresh(self, _value):
        return None


@pytest.mark.asyncio
async def test_whatsapp_disabled_does_not_create_outbox_row():
    from app.services.whatsapp_notification_service import enqueue_whatsapp_notification

    tenant_id, lead_id = uuid.uuid4(), uuid.uuid4()
    db = _FakeDB([SimpleNamespace(whatsapp_enabled=False)])
    result = await enqueue_whatsapp_notification(
        db, tenant_id=tenant_id, lead_id=lead_id, call_id=uuid.uuid4(), event_type="interested"
    )
    assert result["reason"] == "tenant_disabled"
    assert db.added == []
    assert db.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lead", "reason"),
    [
        (SimpleNamespace(phone=None, custom_fields_json='{"whatsapp_opt_in": true}'), "phone_missing"),
        (SimpleNamespace(phone="+15550000000", custom_fields_json="{}"), "opt_in_missing"),
        (SimpleNamespace(phone="+15550000000", custom_fields_json="{invalid"), "opt_in_missing"),
    ],
)
async def test_notification_requires_phone_and_explicit_opt_in(lead, reason):
    from app.services.whatsapp_notification_service import enqueue_whatsapp_notification

    tenant_id, lead_id = uuid.uuid4(), uuid.uuid4()
    lead.id = lead_id
    lead.tenant_id = tenant_id
    db = _FakeDB([SimpleNamespace(whatsapp_enabled=True), lead])
    result = await enqueue_whatsapp_notification(
        db, tenant_id=tenant_id, lead_id=lead_id, call_id=uuid.uuid4(), event_type="interested"
    )
    assert result["reason"] == reason
    assert db.added == []


@pytest.mark.asyncio
async def test_provider_readiness_prevents_unconfigured_live_outbox(monkeypatch):
    from app.core.config import settings
    from app.services.whatsapp_notification_service import enqueue_whatsapp_notification

    tenant_id, lead_id = uuid.uuid4(), uuid.uuid4()
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, phone="+15550000000",
                           custom_fields_json='{"whatsapp_opt_in": true}')
    db = _FakeDB([
        SimpleNamespace(whatsapp_enabled=True), lead,
        SimpleNamespace(id=tenant_id, name="Workspace"),
    ])
    monkeypatch.setattr(settings, "WHATSAPP_PROVIDER_MODE", "meta_cloud_api")
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "")
    result = await enqueue_whatsapp_notification(
        db, tenant_id=tenant_id, lead_id=lead_id, call_id=uuid.uuid4(), event_type="interested"
    )
    assert result["reason"] == "credentials_missing"
    assert db.added == []


@pytest.mark.asyncio
async def test_interested_outcome_is_idempotently_queued(monkeypatch):
    from app.core.config import settings
    import app.services.whatsapp_notification_service as service

    tenant_id, lead_id, call_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = SimpleNamespace(id=tenant_id, name="Workspace")
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, name="Contact", phone="+15550000000",
                           custom_fields_json=json.dumps({"whatsapp_opt_in": True}))
    rules = SimpleNamespace(whatsapp_enabled=True, timezone="Asia/Kolkata")
    monkeypatch.setattr(settings, "WHATSAPP_PROVIDER_MODE", "mock")
    queued_ids = []
    monkeypatch.setattr(service, "_dispatch", lambda message_id: queued_ids.append(message_id))
    first_db = _FakeDB([rules, lead, tenant, None])
    first = await service.enqueue_whatsapp_notification(
        first_db, tenant_id=tenant_id, lead_id=lead_id, call_id=call_id, event_type="interested"
    )
    assert first["queued"] is True
    assert first_db.commits == 1
    row = first_db.added[0]
    assert row.tenant_id == tenant_id and row.to_number == lead.phone
    assert row.idempotency_key == f"interested:{call_id}"
    assert row.provider == "mock"

    duplicate_db = _FakeDB([rules, lead, tenant, row])
    second = await service.enqueue_whatsapp_notification(
        duplicate_db, tenant_id=tenant_id, lead_id=lead_id, call_id=call_id, event_type="interested"
    )
    assert second["duplicate"] is True
    assert duplicate_db.added == []
    assert len(queued_ids) == 2  # a queued row can be safely redispatched after broker failure


def test_post_call_notification_criteria_only_accepts_interested():
    from app.services.whatsapp_notification_service import should_notify_interested_outcome

    assert should_notify_interested_outcome(SimpleNamespace(lead_status="interested")) is True
    assert should_notify_interested_outcome(SimpleNamespace(lead_status="unknown")) is False
    assert should_notify_interested_outcome(SimpleNamespace(lead_status="not_interested")) is False


@pytest.mark.asyncio
async def test_plivo_meeting_booking_enqueues_only_after_commit(monkeypatch):
    import app.api.v1.plivo as plivo
    import app.services.whatsapp_notification_service as service

    tenant_id, lead_id, call_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    call = SimpleNamespace(id=call_id, tenant_id=tenant_id, lead_id=lead_id,
                           status="in_progress", telephony_provider="plivo")
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, email="attendee@example.test")
    rules = SimpleNamespace(tenant_id=tenant_id, timezone="UTC", meeting_booking_enabled=True)
    db = _FakeDB([call, lead, rules])

    class _SessionContext:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_args):
            return False

    class _Calendar:
        async def book_meeting(self, **kwargs):
            return SimpleNamespace(external_event_id="external-event", join_url="https://calendar.test/meet")

    monkeypatch.setattr(plivo, "AsyncSessionLocal", _SessionContext)
    monkeypatch.setattr(plivo, "get_calendar_provider", lambda _name: _Calendar())
    async def enqueue_after_commit(*_args, **_kwargs):
        assert db.commits == 1
        return {"queued": True}

    notification = AsyncMock(side_effect=enqueue_after_commit)
    monkeypatch.setattr(service, "enqueue_whatsapp_notification", notification)
    start_iso = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()

    result = await plivo._book_plivo_meeting(
        str(call_id), start_iso=start_iso, duration_minutes=30, title="Discovery"
    )
    assert result["booked"] is True
    assert db.commits == 1
    notification.assert_awaited_once()
    assert notification.await_args.kwargs["meeting_id"] == uuid.UUID(result["meeting_id"])


@pytest.mark.asyncio
async def test_manual_meeting_route_enqueues_only_after_booked_commit(monkeypatch):
    from app.api.v1 import meetings
    import app.services.whatsapp_notification_service as service
    from app.schemas.meeting import MeetingCreateRequest

    tenant_id, lead_id = uuid.uuid4(), uuid.uuid4()
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, email="attendee@example.test")
    db = _FakeDB([lead])

    class _Calendar:
        async def book_meeting(self, **kwargs):
            return SimpleNamespace(external_event_id="external-event", join_url="https://calendar.test/meet")

    monkeypatch.setattr(meetings, "get_calendar_provider", lambda _name: _Calendar())
    async def enqueue_after_commit(*_args, **_kwargs):
        assert db.commits == 1
        return {"queued": True}

    notification = AsyncMock(side_effect=enqueue_after_commit)
    monkeypatch.setattr(service, "enqueue_whatsapp_notification", notification)
    payload = MeetingCreateRequest(
        lead_id=lead_id, title="Discovery", scheduled_at=datetime.now(timezone.utc) + timedelta(days=2),
        duration_minutes=30,
    )

    created = await meetings.create_meeting(
        payload, ctx=SimpleNamespace(tenant_id=tenant_id), db=db,
    )
    assert created.status == "booked"
    assert db.commits == 1
    notification.assert_awaited_once()
    assert notification.await_args.kwargs["meeting_id"] == created.id


@pytest.mark.asyncio
async def test_whatsapp_webhook_keeps_signature_verification_and_updates_status(monkeypatch):
    import json
    from starlette.requests import Request
    from app.api.v1 import webhooks
    from app.core.config import settings
    message = SimpleNamespace(status="sent")
    db = _FakeDB([message])
    signed_bodies = []

    class _Provider:
        provider_name = "meta_cloud_api"

        def verify_webhook_signature(self, *, headers, body):
            signed_bodies.append((headers, body))
            return True

    monkeypatch.setattr(settings, "WHATSAPP_PROVIDER_MODE", "meta_cloud_api")
    monkeypatch.setattr(webhooks, "get_whatsapp_provider", lambda: _Provider())
    payload = {"entry": [{"changes": [{"value": {"statuses": [{"id": "provider-id", "status": "delivered"}]}}]}]}
    body = json.dumps(payload).encode()

    class _Receive:
        async def __call__(self):
            return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "headers": [(b"x-hub-signature-256", b"sha256=present")]}, receive=_Receive())
    result = await webhooks.whatsapp_status(request, db)
    assert result == {"ok": True}
    assert message.status == "delivered"
    assert signed_bodies and signed_bodies[0][1] == body


def test_meta_webhook_signature_fails_closed_without_app_secret(monkeypatch):
    from app.core.config import settings
    from app.providers.whatsapp.base import MetaCloudAPIWhatsAppProvider

    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")
    assert not MetaCloudAPIWhatsAppProvider().verify_webhook_signature(
        headers={"x-hub-signature-256": "sha256=anything"}, body=b"{}"
    )


def test_outbox_worker_sends_once_and_marks_delivery(monkeypatch):
    from app.workers import tasks
    import app.providers.whatsapp.base as provider_module
    import app.services.whatsapp_notification_service as notification_service

    message = SimpleNamespace(
        id=uuid.uuid4(), status="queued", provider="mock", tenant_id=uuid.uuid4(),
        body=json.dumps({"parameters": ["Contact", "Workspace"]}),
        template_name="interested_follow_up", to_number="+15550000000",
        provider_message_id=None, error=None,
    )
    db = _FakeDB([message])

    class _SessionContext:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_args):
            return False

    class _Provider:
        async def send_template(self, **kwargs):
            assert kwargs["to_number"] == message.to_number
            assert kwargs["parameters"] == ["Contact", "Workspace"]
            return SimpleNamespace(provider_message_id="provider-message", status="sent")

    monkeypatch.setattr(tasks, "AsyncSessionLocal", _SessionContext)
    monkeypatch.setattr(provider_module, "get_whatsapp_provider", lambda _name: _Provider())
    monkeypatch.setattr(notification_service, "outbox_notification_is_still_eligible", AsyncMock(return_value=True))
    assert tasks.dispatch_whatsapp_message.run(str(message.id)) == "sent"
    assert message.status == "sent"
    assert message.provider_message_id == "provider-message"
    assert db.commits == 1


def test_outbox_worker_records_sanitized_failure_and_retries(monkeypatch):
    from app.workers import tasks
    import app.providers.whatsapp.base as provider_module
    import app.services.whatsapp_notification_service as notification_service

    message = SimpleNamespace(
        id=uuid.uuid4(), status="queued", provider="mock", tenant_id=uuid.uuid4(),
        body='{"parameters": []}', template_name="interested_follow_up", to_number="+15550000000",
        provider_message_id=None, error=None,
    )
    db = _FakeDB([message, message])

    class _SessionContext:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_args):
            return False

    class _Provider:
        async def send_template(self, **_kwargs):
            raise RuntimeError("private provider response must not be persisted")

    monkeypatch.setattr(tasks, "AsyncSessionLocal", _SessionContext)
    monkeypatch.setattr(provider_module, "get_whatsapp_provider", lambda _name: _Provider())
    monkeypatch.setattr(notification_service, "outbox_notification_is_still_eligible", AsyncMock(return_value=True))
    # Direct Celery task invocation re-raises the original error; in worker
    # context the same path schedules a bounded Celery retry.
    with pytest.raises(RuntimeError):
        tasks.dispatch_whatsapp_message.run(str(message.id))
    assert message.status == "failed"
    assert message.error == "RuntimeError"
