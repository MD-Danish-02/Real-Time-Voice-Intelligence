"""Offline regression tests for grounded Plivo replies, Sheets write-back, and callbacks."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api.v1.callbacks import CallbackUpdate, list_callbacks, update_callback
from app.core.config import settings
from app.models.enums import CallbackStatus
from app.providers.crm.google_sheets import GoogleSheetsCRMProvider
from app.providers.provider_safety import allow_mocked_provider_transport
from app.security.tenant import RequestContext
from app.services import knowledge_service
from app.workers.tasks import _plivo_post_call_llm_mode


def test_devanagari_hinglish_and_english_embedding_is_nonempty_and_deterministic():
    samples = (
        "हमारी सेवा की कीमत क्या है",
        "hamari service ki pricing kya hai",
        "What is the service price",
    )
    for sample in samples:
        vector = knowledge_service._local_hash_embedding(sample)
        assert len(vector) == 384
        assert sum(abs(value) for value in vector) > 0
        assert vector == knowledge_service._local_hash_embedding(sample)


def test_crm_status_transition_only_requeues_idle_never_called_leads():
    from app.models.enums import CallingStatus
    from app.services.crm_service import _crm_status_update_may_trigger_first_call

    idle = SimpleNamespace(attempt_count=0, last_call_id=None, calling_status=CallingStatus.NOT_CALLED.value)
    assert _crm_status_update_may_trigger_first_call(
        created=False, previous_status="new", current_status="eligible", call_state=idle
    )
    assert not _crm_status_update_may_trigger_first_call(
        created=False, previous_status="eligible", current_status="eligible", call_state=idle
    )
    completed = SimpleNamespace(attempt_count=1, last_call_id=uuid.uuid4(), calling_status="called")
    assert not _crm_status_update_may_trigger_first_call(
        created=False, previous_status="new", current_status="eligible", call_state=completed
    )


def test_grounding_decline_matches_roman_hinglish_even_if_whisper_says_english():
    from app.providers.voice.groq_adapters import GroqStreamingLLMProcessor

    processor = GroqStreamingLLMProcessor(call_id="call-language", client=object())
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "haan mujhe pricing batao please"})
    response = processor._out_of_scope_response()
    assert "pakki business jaankari" in response


@pytest.mark.asyncio
async def test_knowledge_search_is_tenant_scoped_and_processed_only(monkeypatch):
    tenant_id = uuid.uuid4()
    captured = {}

    class Rows:
        def all(self):
            return [{
                "content": "Price: seven hundred rupees",
                "semantic_similarity": 0.91,
                "title": "Pricing",
                "document_id": "doc",
            }]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            captured["sql"] = str(statement)
            captured["params"] = params
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, "कीमत kya hai", top_k=3)
    assert len(hits) == 1
    assert "kd.tenant_id = :tenant_id" in captured["sql"]
    assert "kd.status = :processed_status" in captured["sql"]
    assert captured["params"]["processed_status"] == "processed"
    assert captured["params"]["tenant_id"] == str(tenant_id)


class _FakeGroqStream:
    def __init__(self, text):
        self.text = text

    def __aiter__(self):
        async def chunks():
            delta = SimpleNamespace(content=self.text, tool_calls=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])
        return chunks()


class _FakeGroqClient:
    def __init__(self, text):
        self.request = None
        self.text = text
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.request = kwargs
        return _FakeGroqStream(self.text)


@pytest.mark.asyncio
async def test_grounding_context_is_injected_and_unmatched_model_claim_is_never_spoken(monkeypatch):
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.frames.frames import TTSSpeakFrame
    from app.providers.voice.groq_adapters import GroqStreamingLLMProcessor

    client = _FakeGroqClient("A fabricated general-world answer.")
    processor = GroqStreamingLLMProcessor(call_id="call-test", client=client)
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "Tell me an unsupported fact"})
    processor.configure_grounding_provider(AsyncMock(return_value={"knowledge": [], "call_context": {}}))
    emitted = []
    processor.push_frame = AsyncMock(side_effect=lambda frame, direction: emitted.append(frame))
    await processor._stream_response(FrameDirection.DOWNSTREAM)
    speech = [frame.text for frame in emitted if isinstance(frame, TTSSpeakFrame)]
    assert len(speech) == 1
    assert "verified" in speech[0].lower()
    assert "fabricated" not in speech[0].lower()

    supported_client = _FakeGroqClient("Our listed plan costs seven hundred rupees.")
    grounded = GroqStreamingLLMProcessor(call_id="call-grounded", client=supported_client)
    grounded._messages.append({"role": "user", "content": "What is the plan price?"})
    grounded.configure_grounding_provider(AsyncMock(return_value={
        "call_context": {},
        "knowledge": [{
            "content": "Our listed plan costs seven hundred rupees.",
            "document_title": "Pricing",
            "score": 1.0,
        }],
    }))
    spoken = []
    grounded.push_frame = AsyncMock(side_effect=lambda frame, direction: spoken.append(frame))
    await grounded._stream_response(FrameDirection.DOWNSTREAM)
    system_context = supported_client.request["messages"][1]["content"]
    assert "seven hundred rupees" in system_context
    assert any(isinstance(frame, TTSSpeakFrame) for frame in spoken)


@pytest.mark.asyncio
async def test_google_sheets_writeback_uses_stable_id_and_mapped_cells(monkeypatch):
    monkeypatch.setenv("ENV", "test")
    captured = []

    class Response:
        status_code = 200
        text = ""

        def json(self):
            return {"values": [["lead-7", "Asha", "+919876543210", "New", "Prior note", ""]]}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return Response()

        async def post(self, url, **kwargs):
            captured.append((url, kwargs["json"]))
            return Response()

    monkeypatch.setattr("app.providers.crm.google_sheets.httpx.AsyncClient", Client)
    columns = ["external_id", "name", "phone", "status", "notes", "call_outcome"]
    with allow_mocked_provider_transport("google_sheets"):
        provider = GoogleSheetsCRMProvider()
        await provider.update_lead(
            access_token="unit-test-access-token", provider_lead_id="sheet:lead-7",
            fields={"status": "Interested"}, spreadsheet_id="sheet-id",
            sheet_range="'Leads'!A2:ZZ", columns=columns,
        )
        await provider.create_activity(
            access_token="unit-test-access-token", provider_lead_id="sheet:lead-7",
            activity={"call_outcome": "interested", "call_timestamp": "2026-01-01T00:00:00+00:00"},
            spreadsheet_id="sheet-id", sheet_range="'Leads'!A2:ZZ", columns=columns,
        )
        await provider.create_note(
            access_token="unit-test-access-token", provider_lead_id="sheet:lead-7", note="Call summary",
            spreadsheet_id="sheet-id", sheet_range="'Leads'!A2:ZZ", columns=columns,
        )
    assert provider._row_to_lead(["lead-7", "Asha", "+919876543210"], columns, 2).provider_lead_id == "sheet:lead-7"
    assert captured[0][1]["data"][0]["range"] == "'Leads'!D2"
    assert captured[0][1]["data"][0]["values"] == [["Interested"]]
    assert captured[1][1]["data"][0]["range"] == "'Leads'!F2"
    assert captured[2][1]["data"][0]["range"] == "'Leads'!E2"
    assert captured[2][1]["data"][0]["values"] == [["Prior note\nCall summary"]]


def test_google_sheets_oauth_requests_write_scope(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "synthetic-client-id")
    monkeypatch.setattr(settings, "GOOGLE_SHEETS_REDIRECT_URI", "https://app.example.test/oauth")
    url = GoogleSheetsCRMProvider().get_authorization_url(state="synthetic-state")
    assert parse_qs(urlsplit(url).query)["scope"] == ["https://www.googleapis.com/auth/spreadsheets"]


def test_post_call_analysis_uses_groq_only_when_the_stream_adapter_is_explicit(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER_MODE", "mock")
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", True)
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_ADAPTER", "app.providers.voice.groq_adapters:create_llm")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "test-key")
    assert _plivo_post_call_llm_mode() == "groq"
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", False)
    assert _plivo_post_call_llm_mode() == "mock"


@pytest.mark.asyncio
async def test_post_call_crm_status_writeback_does_not_require_optional_note_columns(monkeypatch):
    from app.services import call_service

    tenant_id, connection_id = uuid.uuid4(), uuid.uuid4()
    connection = SimpleNamespace(
        id=connection_id, tenant_id=tenant_id, status="connected", provider="google_sheets",
        field_mapping_json='{"spreadsheet_id":"sheet-id","sheet_range":"Leads!A2:ZZ","columns":["phone","status"]}',
        created_at=datetime.now(timezone.utc),
    )
    lead = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=tenant_id, crm_connection_id=connection_id,
        crm_provider="google_sheets", provider_lead_id="phone:919876543210",
    )
    call = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=tenant_id, status="completed", ended_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc), duration_seconds=24,
    )
    analysis = SimpleNamespace(lead_status="interested", intent="purchase_interest", summary=None, next_action=None)

    class Result:
        def __init__(self, value=None):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalars(self):
            return SimpleNamespace(first=lambda: self.value)

    class DB:
        def __init__(self):
            self.results = [Result(SimpleNamespace(crm_auto_update_enabled=True)), Result(connection), Result(None)]

        async def execute(self, statement):
            return self.results.pop(0)

    class CRM:
        def __init__(self):
            self.updated = []

        async def update_lead(self, **kwargs):
            self.updated.append(kwargs)

        async def create_activity(self, **kwargs):
            return None

        async def create_note(self, **kwargs):
            raise AssertionError("An unmapped optional note field should not be written.")

    crm = CRM()
    monkeypatch.setattr("app.services.crm_service.get_valid_access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr("app.providers.crm.factory.get_crm_provider", lambda provider: crm)
    assert await call_service.sync_post_call_to_crm(DB(), tenant_id, lead, call, analysis)
    assert crm.updated[0]["provider_lead_id"] == lead.provider_lead_id
    assert crm.updated[0]["fields"] == {"status": "interested"}
    assert crm.updated[0]["spreadsheet_id"] == "sheet-id"


@pytest.mark.asyncio
async def test_callbacks_list_is_tenant_scoped_and_patch_returns_updated_lead():
    tenant_id, other_tenant_id = uuid.uuid4(), uuid.uuid4()
    callback_id, lead_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    callback = SimpleNamespace(
        id=callback_id, tenant_id=tenant_id, lead_id=lead_id, call_id=None,
        callback_at=now + timedelta(days=1), timezone="Asia/Kolkata", reason="Requested later",
        status=CallbackStatus.SCHEDULED.value, created_at=now, updated_at=now,
    )
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id, name="Asha", phone="+919876543210")
    ctx = RequestContext(user_id=uuid.uuid4(), tenant_id=tenant_id, role="admin")

    class Rows:
        def all(self):
            return [(callback, lead)]

    class Result:
        def __init__(self, value=None):
            self.value = value

        def all(self):
            return [(callback, lead)]

        def scalar_one_or_none(self):
            return self.value

    class DB:
        def __init__(self):
            self.call_state = SimpleNamespace(callback_at=callback.callback_at)
            self.results = [Result(callback), Result(self.call_state), Result(None), Result(lead)]
            self.commits = 0
            self.statements = []

        async def execute(self, query):
            self.statements.append(str(query))
            return self.results.pop(0)

        async def commit(self):
            self.commits += 1

        async def refresh(self, obj):
            return None

    db = DB()
    listed = await list_callbacks(status=None, limit=100, offset=0, ctx=ctx, db=db)
    assert listed[0]["lead_name"] == "Asha"
    assert str(tenant_id) == listed[0]["tenant_id"]
    assert any("callbacks.tenant_id" in statement for statement in db.statements)
    db = DB()
    updated = await update_callback(
        callback_id,
        CallbackUpdate(status=CallbackStatus.COMPLETED.value, reason="Completed by team"),
        ctx=ctx,
        db=db,
    )
    assert updated["status"] == CallbackStatus.COMPLETED.value
    assert updated["reason"] == "Completed by team"
    assert db.call_state.callback_at is None
    assert db.commits == 1

    class MissingDB(DB):
        def __init__(self):
            self.results = [Result(None)]
            self.statements = []

    with pytest.raises(Exception) as exc_info:
        await update_callback(uuid.uuid4(), CallbackUpdate(status="canceled"), ctx=ctx, db=MissingDB())
    assert getattr(exc_info.value, "status_code", None) == 404


def test_callback_status_validation_rejects_unsupported_state():
    with pytest.raises(ValueError):
        CallbackUpdate(status="unknown")
