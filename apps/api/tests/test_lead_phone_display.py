"""Offline regressions separating phone display from permission to dial."""
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.v1 import leads as routes
from app.models.lead import Lead
from app.providers.crm.base import NormalizedLead
from app.services import crm_service, call_service


@pytest.mark.parametrize("raw,expected,valid", [
    ("+91 99990-00001", "919999000001", True),
    ("919999000001", "919999000001", True),
    ("9.18883E+11", "9.18883E+11", False),
    ("9.1707E+15", "9.1707E+15", False),
    ("9170700000000000", "9170700000000000", False),
    ("12345", "12345", False),
])
def test_phone_display_never_hides_source_or_relaxes_validation(raw, expected, valid):
    assert crm_service.display_lead_phone(raw) == expected
    assert (crm_service.normalize_phone(raw) is not None) is valid


@pytest.mark.parametrize("source,expected", [
    ({"Phone Number": "9.18883E+11"}, "9.18883E+11"),
    ({"phone": "+91 99990 00001"}, "919999000001"),
    ({"phone": "9999000001", "mobile": "8888000002"}, None),
    ({"name": "Caller", "company": "Example", "email": "lead@example.test"}, None),
    (["9999000001"], None),
])
def test_missing_phone_uses_only_unambiguous_same_lead_source_field(source, expected):
    assert crm_service.display_lead_phone(None, None, json.dumps(source)) == expected
    assert crm_service.display_lead_phone(None, None, "truncated{") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_phone,source,expected", [
    ("9.18883E+11", {}, "9.18883E+11"),
    (None, {"Phone Number": "9.1707E+15"}, "9.1707E+15"),
    ("+91 99990 00001", {}, "919999000001"),
])
async def test_list_and_detail_return_phone_instead_of_null(stored_phone, source, expected):
    tenant_id = uuid.uuid4()
    lead = Lead(id=uuid.uuid4(), tenant_id=tenant_id, name="Example Lead", phone=stored_phone,
                crm_provider="file_import", created_at=datetime.now(timezone.utc),
                source_metadata_json=json.dumps(source))
    count, rows, states, detail, state = [MagicMock() for _ in range(5)]
    count.scalar_one.return_value = 1
    rows.scalars.return_value.all.return_value = [lead]
    states.scalars.return_value.all.return_value = []
    detail.scalar_one_or_none.return_value = lead
    state.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(side_effect=[count, rows, states, detail, state]))
    ctx = SimpleNamespace(tenant_id=tenant_id)
    page = await routes.list_leads(q=None, crm_status=None, page=1, page_size=25, sort="created_at", desc=True, ctx=ctx, db=db)
    item = await routes.get_lead(lead.id, ctx=ctx, db=db)
    assert page.items[0].phone == item.phone == expected
    assert page.items[0].phone_valid == item.phone_valid == bool(crm_service.normalize_phone(stored_phone))
    assert lead.phone == stored_phone  # read paths never change persisted data
    for invocation in db.execute.await_args_list:
        assert tenant_id in invocation.args[0].compile().params.values()


@pytest.mark.asyncio
async def test_crm_sync_retains_invalid_source_phone_without_making_it_dialable(monkeypatch):
    tenant_id = uuid.uuid4()
    lead = Lead(id=uuid.uuid4(), tenant_id=tenant_id, crm_provider="google_sheets", crm_status="New")
    state = SimpleNamespace(attempt_count=0, calling_status="not_called", last_call_id=None)
    lead_result, state_result = MagicMock(), MagicMock()
    lead_result.scalar_one_or_none.return_value = lead
    state_result.scalar_one_or_none.return_value = state
    db = SimpleNamespace(execute=AsyncMock(side_effect=[lead_result, state_result]), flush=AsyncMock())
    monkeypatch.setattr(crm_service, "apply_dnc_state", AsyncMock())
    raw = "9.18883E+11"
    result, created = await crm_service._upsert_lead(
        db, tenant_id, SimpleNamespace(id=uuid.uuid4(), provider="google_sheets"),
        NormalizedLead(provider_lead_id="row-test", name="Example Lead", phone=raw, company="Example",
                       crm_status="New", raw={"phone": raw}),
    )
    assert not created and result.phone == raw and result.normalized_phone is None
    assert result.company == "Example"


@pytest.mark.asyncio
async def test_visible_scientific_number_is_rejected_before_any_provider_call(monkeypatch):
    from app.eligibility.engine import EligibilityResult
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())
    monkeypatch.setattr(call_service, "evaluate_eligibility", lambda **kwargs: EligibilityResult(True, "OK", "CALL"))
    monkeypatch.setattr(call_service, "_outbound_pipeline_blocker", lambda *args: None)
    provider = MagicMock(side_effect=AssertionError("Invalid source number must not dial"))
    monkeypatch.setattr(call_service, "get_telephony_provider", provider)
    state = SimpleNamespace(calling_status="queued", attempt_count=0)
    job = SimpleNamespace(status="locked", error=None)
    call = await call_service.dispatch_call_job(
        db, job, object(), object(),
        SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), phone="9.18883E+11", normalized_phone=None),
        state, "plivo", "https://voice.example.test",
    )
    assert call is None and state.attempt_count == 0
    assert job.status == "canceled" and "INVALID_PHONE" in job.error
    provider.assert_not_called()
