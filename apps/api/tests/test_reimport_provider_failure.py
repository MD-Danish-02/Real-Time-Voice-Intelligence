"""A fresh lead may be eligible while the provider rejects its first request."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid
import pytest
from app.api.v1.leads import _visible_calling_status


@pytest.mark.parametrize("attempts", [0, 1])
def test_recorded_provider_failure_is_visible_without_consuming_attempts(attempts):
    state = SimpleNamespace(calling_status="not_called", last_call_result="failed", attempt_count=attempts)
    assert _visible_calling_status(state) == "failed"
    assert state.calling_status == "not_called" and state.attempt_count == attempts


@pytest.mark.parametrize("status", ["queued", "calling", "do_not_call", "exhausted"])
def test_previous_failure_cannot_override_current_queue_or_safety_state(status):
    state = SimpleNamespace(calling_status=status, last_call_result="failed", attempt_count=0)
    assert _visible_calling_status(state) == status


def test_new_reimport_without_dial_failure_remains_not_called():
    state = SimpleNamespace(calling_status="not_called", last_call_result=None, attempt_count=0)
    assert _visible_calling_status(state) == "not_called"


@pytest.mark.asyncio
async def test_reimport_job_provider_rejection_releases_slot_without_consuming_attempt(monkeypatch):
    from app.services import call_service, audit_service
    from app.providers.telephony.base import TelephonyProviderError
    from app.eligibility.engine import EligibilityResult
    from app.models.call import CallEvent
    from test_outbound_pipeline_routing import _FakeDB
    monkeypatch.setattr(call_service, "evaluate_eligibility", lambda **kwargs: EligibilityResult(True, "NEW_LEAD", "CALL"))
    monkeypatch.setattr(call_service, "_outbound_pipeline_blocker", lambda *args: None)
    acquire, release = AsyncMock(return_value=True), AsyncMock(return_value=True)
    monkeypatch.setattr(call_service, "_acquire_global_outbound_call_lock", acquire)
    monkeypatch.setattr(call_service, "_release_global_outbound_call_lock", release)
    monkeypatch.setattr(audit_service, "record", AsyncMock())
    dial = AsyncMock(side_effect=TelephonyProviderError("Plivo dial failed (HTTP 402)", retryable=False))
    monkeypatch.setattr(call_service, "get_telephony_provider", lambda name: SimpleNamespace(dial=dial))
    lead = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), normalized_phone="919876543210", phone="919876543210")
    state = SimpleNamespace(calling_status="queued", attempt_count=0, last_call_id=None, last_call_at=None)
    job = SimpleNamespace(id=uuid.uuid4(), status="locked", attempt_number=1, error=None)
    db = _FakeDB()
    call = await call_service.dispatch_call_job(db, job, object(), object(), lead, state, "plivo", "https://voice.example.test")
    assert call.lead_id == lead.id and call.status == "failed"
    assert job.status == "failed" and "402" in job.error
    assert state.attempt_count == 0 and _visible_calling_status(state) == "failed"
    assert [event.event_type for event in db.added if isinstance(event, CallEvent)] == ["CALL_DIAL_REQUEST_STARTED", "CALL_FAILED"]
    dial.assert_awaited_once()
    release.assert_awaited_once_with(call.id)


@pytest.mark.asyncio
async def test_http_402_explains_billing_and_is_not_automatically_retryable(monkeypatch):
    from app.providers.telephony import plivo
    from app.providers.telephony.base import TelephonyProviderError
    response = SimpleNamespace(status_code=402)
    client = SimpleNamespace(post=AsyncMock(return_value=response))
    class ClientContext:
        async def __aenter__(self): return client
        async def __aexit__(self, *args): return False
    monkeypatch.setattr(plivo.httpx, "AsyncClient", lambda **kwargs: ClientContext())
    provider = plivo.PlivoTelephonyProvider()
    monkeypatch.setattr(provider, "_auth", lambda: None)
    monkeypatch.setattr(provider, "_base_url", lambda: "https://voice.example.test")
    with pytest.raises(TelephonyProviderError, match="Payment required") as error:
        await provider.dial(to_number="919876543210", from_number="15555550000", webhook_url="https://voice.example.test", metadata={"call_id":str(uuid.uuid4())})
    assert error.value.retryable is False
    client.post.assert_awaited_once()
