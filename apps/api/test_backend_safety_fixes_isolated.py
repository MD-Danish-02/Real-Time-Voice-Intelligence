"""Mock-only tests for safe backend recovery, grounding, CRM and Redis ownership."""
import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.providers.crm.base import NormalizedLead, SyncPage
from app.providers.crm.google_sheets import GoogleSheetsCRMProvider
from app.services import eligibility_service, knowledge_service
from app.eligibility.engine import evaluate_eligibility


def _eligible_objects():
    tenant = SimpleNamespace(is_active=True)
    rules = SimpleNamespace(
        auto_call_enabled=True, consent_required=False, allowed_crm_statuses="",
        max_attempts=5, retry_interval_minutes=0, timezone="UTC",
        calling_days_mask=127, calling_hours_start=__import__("datetime").time(0),
        calling_hours_end=__import__("datetime").time(23, 59, 59),
    )
    lead = SimpleNamespace(normalized_phone="+15551234567", phone="+15551234567", crm_status="new")
    call_state = SimpleNamespace(
        do_not_call=False, eligible=True, calling_status="calling", attempt_count=0,
        callback_at=None, next_call_at=None, last_call_at=None,
    )
    return tenant, rules, lead, call_state


@pytest.mark.asyncio
async def test_active_call_is_never_bypassed_by_test_lock_flag(monkeypatch):
    from app.eligibility import engine

    monkeypatch.setattr(engine, "active_call_lock_testing_bypass_enabled", lambda: True)
    tenant, rules, lead, state = _eligible_objects()
    result = evaluate_eligibility(
        tenant=tenant, rules=rules, lead=lead, call_state=state,
        already_has_active_call_job=True, active_call_exists=True,
    )
    assert not result.eligible
    assert result.reason == "CALL_IN_PROGRESS"


@pytest.mark.asyncio
async def test_redis_lock_release_uses_atomic_owner_check():
    calls = []

    class FakeRedis:
        owner = "new-owner"

        async def eval(self, script, key_count, key, token):
            calls.append((script, key_count, key, token))
            if self.owner == token:
                self.owner = None
                return 1
            return 0

    redis = FakeRedis()
    deleted = await eligibility_service._release_owned_lock(redis, "lead-lock", "expired-owner")
    assert deleted == 0
    assert redis.owner == "new-owner"
    assert calls[0][1:] == (1, "lead-lock", "expired-owner")
    assert "GET" in calls[0][0] and "DEL" in calls[0][0]


@pytest.mark.asyncio
async def test_stale_post_submit_job_is_preserved_and_never_retried(monkeypatch):
    from app.workers import tasks

    job = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), status="locked",
        error=tasks.DIAL_REQUEST_STARTED, reason="scheduled",
    )
    call = SimpleNamespace(id=uuid.uuid4(), tenant_id=job.tenant_id, provider_call_id=None)

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, statement):
            if not hasattr(self, "calls"):
                self.calls = 0
            self.calls += 1
            return Result(job if self.calls == 1 else call if self.calls == 3 else call.id)

        async def commit(self):
            return None

    monkeypatch.setattr(tasks, "AsyncSessionLocal", FakeDB)
    reconciliation = []

    async def reconcile(db, current_call):
        reconciliation.append(current_call)
        return "ambiguous"

    monkeypatch.setattr("app.services.call_service.reconcile_plivo_call_status", reconcile)
    safe_to_retry = await tasks._release_dial_job_after_error(
        str(job.id), retryable=True, error_type="RuntimeError",
    )
    assert not safe_to_retry
    assert job.status == "dispatched"
    assert "Automatic redial is disabled" in job.error
    assert reconciliation == [call]


@pytest.mark.asyncio
async def test_knowledge_search_handles_hindi_hinglish_english_and_rejects_hash_only_hits(monkeypatch):
    from app.models.enums import KnowledgeStatus

    rows = [
        {"content": "हमारी कीमत पाँच सौ रुपये है", "title": "Hindi", "document_id": "hi", "semantic_similarity": 0.99},
        {"content": "Pricing starts at five hundred rupees", "title": "English", "document_id": "en", "semantic_similarity": 0.42},
        {"content": "The office is near the railway station", "title": "Unrelated", "document_id": "other", "semantic_similarity": 0.99},
    ]

    class Mappings:
        def all(self):
            return rows

    class Result:
        def mappings(self):
            return Mappings()

    class FakeDB:
        statements = []

        async def execute(self, statement, params):
            self.statements.append((str(statement), params))
            assert params["processed_status"] == KnowledgeStatus.PROCESSED.value
            return Result()

    db = FakeDB()
    hindi = await knowledge_service.search_knowledge(db, uuid.uuid4(), "हमारी कीमत क्या है")
    hinglish = await knowledge_service.search_knowledge(db, uuid.uuid4(), "mujhe pricing batao please")
    english = await knowledge_service.search_knowledge(db, uuid.uuid4(), "pricing rupees")
    assert [item["document_id"] for item in hindi] == ["hi"]
    assert [item["document_id"] for item in hinglish] == ["en"]
    assert [item["document_id"] for item in english] == ["en"]
    assert all(item["score"] >= 0.25 for result in (hindi, hinglish, english) for item in result)


def test_groq_grounding_rejects_missing_or_low_relevance_evidence():
    from app.providers.voice.groq_adapters import GroqStreamingLLMProcessor

    assert GroqStreamingLLMProcessor._usable_grounding_items([{"content": "x"}]) == []
    assert GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "unrelated", "score": 0.1},
    ]) == []
    accepted = GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "approved fact", "score": 0.25},
    ])
    assert accepted[0]["content"] == "approved fact"


@pytest.mark.asyncio
async def test_post_call_crm_does_not_fall_back_to_unrelated_provider(monkeypatch):
    from app.services.call_service import sync_post_call_to_crm

    rules = SimpleNamespace(crm_auto_update_enabled=True)

    class Result:
        def __init__(self, scalar=None):
            self.scalar = scalar

        def scalar_one_or_none(self):
            return self.scalar

        def scalars(self):
            return self

        def first(self):
            return None

    class FakeDB:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(str(statement))
            return Result(rules if len(self.statements) == 1 else None)

    db = FakeDB()
    lead = SimpleNamespace(crm_connection_id=uuid.uuid4(), crm_provider="google_sheets", id=uuid.uuid4())
    result = await sync_post_call_to_crm(db, uuid.uuid4(), lead, SimpleNamespace(), SimpleNamespace())
    assert result is False
    assert len(db.statements) == 3  # rules, exact connection, same-provider fallback only
    assert "crm_connections.provider" in db.statements[2]


@pytest.mark.asyncio
async def test_sheets_writeback_rechecks_stable_identity_and_uses_current_row(monkeypatch):
    provider = GoogleSheetsCRMProvider()
    lead_id = "phone:15551234567"
    pages = [
        SyncPage(leads=[NormalizedLead(provider_lead_id=lead_id, raw={"_sheet_row_number": 3})], next_cursor=None, has_more=False),
        SyncPage(leads=[NormalizedLead(provider_lead_id=lead_id, raw={"_sheet_row_number": 8})], next_cursor=None, has_more=False),
    ]

    async def fetch_leads(**kwargs):
        return pages.pop(0)

    writes = []

    class Response:
        status_code = 200

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            writes.append(kwargs["json"]["data"])
            return Response()

    monkeypatch.setattr(provider, "fetch_leads", fetch_leads)
    monkeypatch.setattr("app.providers.crm.google_sheets.httpx.AsyncClient", lambda **kwargs: Client())
    await provider._write_back_fields(
        access_token="mock-token", provider_lead_id=lead_id,
        fields={"call_status": "completed"}, spreadsheet_id="sheet",
        sheet_range="Leads!A2:F", columns=["phone", "call_status"],
    )
    assert writes[0][0]["range"] == "'Leads'!B8"
