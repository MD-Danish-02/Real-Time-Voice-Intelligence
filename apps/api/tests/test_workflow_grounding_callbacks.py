"""Offline regression tests for grounded Plivo replies, Sheets write-back, and callbacks."""
import uuid
import json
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
from app.services import call_service
from app.workers.tasks import _plivo_post_call_llm_mode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meeting_row, meeting_requested, expected_status",
    [(None, True, "Not booked"), (None, False, "Not booked"),
     (SimpleNamespace(id=uuid.uuid4()), True, "Booked")],
)
async def test_post_call_booking_truth_comes_only_from_committed_meeting(
    monkeypatch, meeting_row, meeting_requested, expected_status
):
    class Result:
        def scalar_one_or_none(self):
            return meeting_row

    db = SimpleNamespace(
        execute=AsyncMock(return_value=Result()), add=lambda value: None,
        commit=AsyncMock(), refresh=AsyncMock(),
    )
    llm = SimpleNamespace(structured_completion=AsyncMock(return_value={
        "summary": "The caller said the meeting was booked.", "meeting_requested": meeting_requested,
        "next_action": "meeting_booked", "lead_status": "meeting scheduled",
        "requirements": ["17 December 2026, 9:00 AM, 30 minutes"],
        "questions": ["privacy compliance"], "confidence": 0.9,
        "evidence": {
            "lead_status": ["Please arrange a meeting"],
            "next_action": ["Please arrange a meeting"],
            "meeting_requested": ["Please arrange a meeting"],
        },
    }))
    monkeypatch.setattr(call_service, "get_llm_provider", lambda mode: llm)
    call = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4())

    caller = "Please arrange a meeting on 17 December 2026, 9:00 AM, 30 minutes about privacy compliance."
    analysis = await call_service.analyze_call(
        db, call, f"Caller: {caller}\nAgent: The meeting is booked.", "mock", caller_utterances=[caller],
    )

    assert analysis.summary.startswith(f"{expected_status}:")
    prompt = llm.structured_completion.await_args.kwargs["messages"][0]["content"]
    assert f"Committed booking state: {expected_status}" in prompt
    if meeting_row is None:
        assert "follow-up needed" in analysis.summary
        assert "17 December 2026, 9:00 AM, 30 minutes" in analysis.summary
        assert "privacy compliance" in analysis.summary
        assert analysis.next_action == "follow_up"
        assert analysis.lead_status != "meeting scheduled"
    else:
        assert analysis.summary.startswith("Booked:")
        assert analysis.next_action == "meeting_booked"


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


@pytest.mark.asyncio
@pytest.mark.parametrize("caller,intent,status,interest,action", [
    ("What does your assessment service cover?", "service_inquiry", "new", "low", "none"),
    ("We need a cybersecurity assessment; please send a proposal.", "service_requirement", "interested", "high", "follow_up"),
    ("No, we are not interested. Please do not contact us again.", "not_interested", "not interested", "none", "none"),
    ("Please call me tomorrow at 10 AM about compliance.", "callback_requested", "interested", "medium", "schedule_callback"),
])
async def test_post_call_classification_requires_actual_caller_evidence(
    monkeypatch, caller, intent, status, interest, action,
):
    from unittest.mock import MagicMock
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(return_value=result), add=lambda value: None,
                         commit=AsyncMock(), refresh=AsyncMock())
    raw = {"intent": intent, "lead_status": status, "interest_level": interest, "next_action": action,
           "summary": "A purchase and meeting were confirmed.", "requirements": [caller, "Invented enterprise budget"],
           "confidence": 0.9, "evidence": {field: [caller] for field in (
               "intent", "lead_status", "interest_level", "next_action",
           )}}
    llm = SimpleNamespace(structured_completion=AsyncMock(return_value=raw))
    monkeypatch.setattr(call_service, "get_llm_provider", lambda mode: llm)
    analysis = await call_service.analyze_call(
        db, SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4()),
        f"Agent: We can arrange a meeting.\nCaller: {caller}", "mock", caller_utterances=[caller],
    )
    assert (analysis.intent, analysis.lead_status, analysis.interest_level, analysis.next_action) == (
        intent, status, interest, action,
    )
    assert "A purchase and meeting were confirmed" not in analysis.summary
    assert "Invented" not in analysis.summary
    assert json.loads(analysis.requirements_json) == [caller]
    assert analysis.follow_up_required is (action != "none")
    assert analysis.meeting_requested is False
    assert analysis.summary.startswith("Not booked:")


@pytest.mark.asyncio
@pytest.mark.parametrize("quote", ["We can book your meeting now.", "The caller wants a proposal.", ""])
async def test_post_call_agent_pitch_or_fabricated_evidence_cannot_create_interested_lead(monkeypatch, quote):
    from unittest.mock import MagicMock
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(return_value=result), add=lambda value: None,
                         commit=AsyncMock(), refresh=AsyncMock())
    raw = {
        "summary": "Meeting booked and customer very interested.", "intent": "purchase",
        "lead_status": "interested", "interest_level": "high", "next_action": "meeting_booked",
        "meeting_requested": True, "follow_up_required": True, "confidence": 0.99,
        "action_items": ["Send a proposal"], "requirements": ["A high-value contract"],
        "evidence": {field: [quote] for field in (
            "intent", "lead_status", "interest_level", "next_action", "meeting_requested", "follow_up_required",
        )},
    }
    llm = SimpleNamespace(structured_completion=AsyncMock(return_value=raw))
    monkeypatch.setattr(call_service, "get_llm_provider", lambda mode: llm)
    analysis = await call_service.analyze_call(
        db, SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4()),
        "Agent: We can book your meeting now.\nCaller: Hello. Please speak English.",
        "mock", caller_utterances=["Hello. Please speak English."],
    )
    assert analysis.intent == analysis.lead_status == analysis.interest_level == "unknown"
    assert analysis.next_action == "none" and analysis.confidence == 0.0
    assert not analysis.meeting_requested and not analysis.follow_up_required
    assert json.loads(analysis.action_items_json) == json.loads(analysis.requirements_json) == []
    assert analysis.summary.startswith("Not booked:")
    assert "very interested" not in analysis.summary and "Meeting booked" not in analysis.summary


@pytest.mark.asyncio
async def test_post_call_pipeline_passes_only_customer_turns_without_rewriting_transcript(monkeypatch):
    from unittest.mock import MagicMock
    segments = [
        {"speaker": "ai", "text": "Are you interested in a proposal?"},
        {"speaker": "customer", "text": "No, thank you."},
    ]
    canonical = "Are you interested in a proposal?\nNo, thank you."
    transcript = SimpleNamespace(full_text=canonical)
    transcript_result, analysis_result = MagicMock(), MagicMock()
    transcript_result.scalars.return_value.first.return_value = transcript
    analysis_result.scalar_one_or_none.return_value = None
    db = SimpleNamespace(execute=AsyncMock(side_effect=[transcript_result, analysis_result]))
    analyze = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(call_service, "analyze_call", analyze)
    call = SimpleNamespace(id=uuid.uuid4(), lead_id=None)
    await call_service.execute_post_call_pipeline(db, call, segments, full_text=canonical, llm_mode="mock")
    analyze.assert_awaited_once_with(db, call, canonical, "mock", caller_utterances=["No, thank you."])
    assert transcript.full_text == canonical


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


@pytest.mark.parametrize("query", [
    "What services do you offer and what is the pricing?",
    "hamari seva ki keemat kya hai",
    "हमारी सेवा की कीमत क्या है",
    "What does the product include?",
    "FAQ: how does delivery work?",
])
@pytest.mark.asyncio
async def test_knowledge_search_builds_cross_language_aliases_and_keeps_provenance(monkeypatch, query):
    tenant_id = uuid.uuid4()
    captured = {}

    class Rows:
        def all(self):
            return [{
                "content": "FAQ answers describe service offerings, products, included local delivery and plan pricing.",
                "semantic_similarity": 0.50,
                "title": "Products and services",
                "document_id": "doc-1",
                "source_type": "faq",
                "source_url": "https://example.com/faq?tracking=private",
                "metadata_json": '{"format":"faq"}',
            }]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            captured["sql"] = str(statement)
            captured["params"] = params
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, query, top_k=3)
    assert hits
    assert "kd.tenant_id = :tenant_id" in captured["sql"]
    assert captured["params"]["tenant_id"] == str(tenant_id)
    assert hits[0]["source_type"] == "faq"
    assert hits[0]["source_url"] == "https://example.com/faq"
    assert hits[0]["source_metadata"] == {"format": "faq"}


@pytest.mark.asyncio
async def test_knowledge_search_matches_colloquial_company_service_question(monkeypatch):
    tenant_id = uuid.uuid4()

    class Rows:
        def all(self):
            return [{
                "content": "VVnT Sequor provides customer analytics services.",
                "semantic_similarity": 0.40,
                "title": "Company overview",
                "document_id": "company-doc",
                "source_type": "document",
                "source_url": None,
                "metadata_json": "{}",
            }]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, _statement, _params):
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(
        DB(), tenant_id, "VVnT Sequor kya karta hai?", top_k=3,
    )
    assert hits and hits[0]["document_id"] == "company-doc"


@pytest.mark.asyncio
async def test_knowledge_search_recovers_dynamic_asr_spelling_variant(monkeypatch):
    tenant_id = uuid.uuid4()
    organization_token = f"tenant{uuid.uuid4().hex[:8]}"
    variant_token = organization_token[:-1] + ("x" if organization_token[-1] != "x" else "y")

    class Rows:
        def all(self):
            return [{"content": f"{organization_token} provides customer analytics services.",
                     "semantic_similarity": 0.40, "title": "Organization overview",
                     "document_id": "tenant-document", "source_type": "website",
                     "source_url": None, "metadata_json": "{}"}]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            assert "kc.tenant_id = :tenant_id" in str(statement)
            assert "kd.tenant_id = :tenant_id" in str(statement)
            assert "kd.status = :processed_status" in str(statement)
            assert params["tenant_id"] == str(tenant_id)
            assert params["processed_status"] == "processed"
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, f"{variant_token} services", top_k=4)
    assert hits and hits[0]["document_id"] == "tenant-document"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "content"),
    [
        (
            "\u0906\u092a\u0915\u0940 \u0915\u0902\u092a\u0928\u0940 \u0915\u094c\u0928-\u0915\u094c\u0928 \u0938\u0940 \u0938\u0930\u094d\u0935\u0940\u0938 \u092a\u094d\u0930\u094b\u0935\u093e\u0907\u0921 \u0915\u0930\u093e\u0924\u0940 \u0939\u0948",
            "The organization provides customer analytics services.",
        ),
        (
            "\u0645\u062c\u06be\u06d2 VVnT \u06a9\u06d2 founder \u06a9\u0648\u0646 \u06c1\u06d2",
            "The organization was founded by its original leadership team.",
        ),
        (
            "who started this organization",
            "The organization was founded by its original leadership team.",
        ),
        (
            "could you tell me who founded your organization and led its establishment",
            "The organization was founded by its original leadership team.",
        ),
    ],
)
async def test_knowledge_search_matches_multilingual_service_and_founder_terms(monkeypatch, query, content):
    tenant_id = uuid.uuid4()

    class Rows:
        def all(self):
            return [{
                "content": content, "semantic_similarity": 0.40, "title": "Overview",
                "document_id": "tenant-kb", "source_type": "website",
                "source_url": "https://example.test/about", "metadata_json": "{}",
            }]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            assert "kc.tenant_id = :tenant_id" in str(statement)
            assert "kd.tenant_id = :tenant_id" in str(statement)
            assert "kd.status = :processed_status" in str(statement)
            assert params["tenant_id"] == str(tenant_id)
            assert params["processed_status"] == "processed"
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, query, top_k=3)
    assert hits and hits[0]["document_id"] == "tenant-kb"


@pytest.mark.asyncio
async def test_knowledge_search_can_select_faq_by_title_without_content_term(monkeypatch):
    tenant_id = uuid.uuid4()

    class Rows:
        def all(self):
            return [{
                "content": "Answers are provided in the knowledge base.",
                "semantic_similarity": 0.1,
                "title": "FAQ",
                "document_id": "tenant-faq",
                "source_type": "faq",
                "source_url": None,
                "metadata_json": "{}",
            }]

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            sql = str(statement)
            assert "kd.title ILIKE" in sql and "kd.source_type ILIKE" in sql
            assert "kc.tenant_id = :tenant_id" in sql
            assert "kd.tenant_id = :tenant_id" in sql
            assert "kd.status = :processed_status" in sql
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, "FAQ", top_k=3)
    assert hits and hits[0]["document_id"] == "tenant-faq"


def test_business_query_aliases_do_not_become_specific_term_coverage_requirements():
    samples = (
        "what services does your organization provide",
        "aapki company kaun si services deti hai",
        "sansthapak kaun hai",
        "who leads this organization",
    )
    for query in samples:
        terms = knowledge_service._knowledge_terms(query)
        specific = terms.difference(knowledge_service._GENERIC_RETRIEVAL_TERMS)
        assert not specific


def test_phonetically_distorted_service_platform_website_queries_expand_generically():
    cases = {
        "\u092a\u094d\u0930\u0935\u0940\u0938\u0947\u0938": "services",
        "\u092a\u094d\u0932\u0947\u0915\u094d\u0938\u092b\u0949\u0930\u094d\u092e": "platform",
        "websites": "website",
        "reach location": "location",
    }
    for noisy_term, expected_term in cases.items():
        query_terms = knowledge_service._knowledge_terms(noisy_term)
        equivalents = set().union(*(
            knowledge_service._QUERY_TERM_EQUIVALENTS.get(term, {term})
            for term in query_terms
        ))
        assert expected_term in equivalents


def test_contextual_retrieval_keeps_short_indirect_followup_and_recent_topic():
    query = knowledge_service.build_contextual_retrieval_query([
        {"role": "user", "content": "What services do you offer?"},
        {"role": "assistant", "content": "We can discuss the service options."},
        {"role": "user", "content": "Aur iska kitna?"},
    ])
    assert "Recent conversation context:" in query
    assert "Follow-up question: Aur iska kitna?" in query


@pytest.mark.asyncio
async def test_empty_knowledge_extraction_is_failed_with_zero_chunks(monkeypatch):
    from app.models.enums import KnowledgeStatus

    class DB:
        async def execute(self, _statement):
            return None

        async def commit(self):
            return None

        async def refresh(self, _document):
            return None

    document = SimpleNamespace(
        id=uuid.uuid4(), title="Empty PDF", source_type="document", source_url=None,
        chunk_count=5, status="processed", error=None,
    )
    result = await knowledge_service.ingest_document(
        DB(), uuid.uuid4(), document, "  \x00 \n ", chunk_segments=[]
    )
    assert result.status == KnowledgeStatus.FAILED.value
    assert result.chunk_count == 0
    assert "No searchable text" in result.error


@pytest.mark.asyncio
async def test_ingestion_keeps_source_context_metadata_on_chunks(monkeypatch):
    from app.models.enums import KnowledgeStatus

    class DB:
        def __init__(self):
            self.added = []

        async def execute(self, _statement):
            return None

        async def commit(self):
            return None

        async def refresh(self, _document):
            return None

        def add(self, row):
            self.added.append(row)

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    db = DB()
    document = SimpleNamespace(
        id=uuid.uuid4(), title="Delivery FAQ", source_type="faq",
        source_url="https://example.com/faq", chunk_count=0, status="pending", error=None,
    )
    result = await knowledge_service.ingest_document(
        db, uuid.uuid4(), document, "Delivery details",
        chunk_segments=[{
            "text": "Delivery details",
            "metadata": {"page_title": "Delivery FAQ", "source_url": "https://example.com/faq"},
        }],
    )
    assert result.status == KnowledgeStatus.PROCESSED.value
    assert result.chunk_count == 1
    metadata = __import__("json").loads(db.added[0].metadata_json)
    assert metadata["title"] == "Delivery FAQ"
    assert metadata["source_type"] == "faq"
    assert metadata["source_url"] == "https://example.com/faq"
    assert metadata["page_title"] == "Delivery FAQ"


@pytest.mark.asyncio
async def test_plivo_grounding_passes_tenant_scoped_context_into_voice_search(monkeypatch):
    from app.api.v1 import plivo as plivo_routes

    tenant_id = uuid.uuid4()
    call = SimpleNamespace(tenant_id=tenant_id, lead_id=None)
    knowledge = [{"content": "Service includes scheduled delivery", "document_id": "doc-1"}]

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    search = AsyncMock(return_value=knowledge)
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)

    result = await plivo_routes._retrieve_plivo_grounded_context(
        call, "call-grounding", "Recent conversation context: asking about our service\nFollow-up question: does it include delivery?"
    )
    assert search.await_args.args[1] == tenant_id
    assert "delivery" in search.await_args.args[2]
    assert result["knowledge"] == knowledge
    assert result["retrieval_status"] == "relevant_evidence"


@pytest.mark.asyncio
async def test_plivo_grounding_filters_malformed_search_items_and_handles_missing_tenant(monkeypatch):
    from app.api.v1 import plivo as plivo_routes

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    search = AsyncMock(return_value=[None, "not a mapping", {"content": "   "},
                                     {"content": "Valid tenant-scoped evidence", "score": 0.8}])
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)
    call = SimpleNamespace(tenant_id=uuid.uuid4(), lead_id=None)
    result = await plivo_routes._retrieve_plivo_grounded_context(call, "safe-shape", "relevant question")
    assert [hit["content"] for hit in result["knowledge"]] == ["Valid tenant-scoped evidence"]

    missing_tenant = await plivo_routes._retrieve_plivo_grounded_context(
        SimpleNamespace(lead_id=None), "missing-tenant", "relevant question",
    )
    assert missing_tenant["knowledge"] == []
    assert missing_tenant["retrieval_status"] == "no_relevant_evidence"
    assert search.await_count == 2


@pytest.mark.asyncio
async def test_search_knowledge_reports_incompatible_database_result_shape(monkeypatch):
    tenant_id = uuid.uuid4()

    class DB:
        async def execute(self, _statement, _params):
            return object()  # Not a SQLAlchemy Result exposing mappings().all().

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    with pytest.raises(TypeError, match="does not expose mappings"):
        await knowledge_service.search_knowledge(DB(), tenant_id, "service coverage")


def test_knowledge_text_normalization_preserves_valid_devanagari():
    text = "\u0928\u092e\u0938\u094d\u0924\u0947, \u0906\u092a \u0915\u0948\u0938\u0947 \u0939\u0948\u0902?"
    assert knowledge_service.normalize_extracted_text(text) == text


def test_sanitized_retrieval_diagnostic_contains_no_exception_message_or_payload():
    from app.services.knowledge_service import sanitized_exception_diagnostics

    exc = AttributeError("private query content has no attribute 'get'", name="get")
    details = sanitized_exception_diagnostics(exc)
    assert details["error_type"] == "AttributeError"
    assert details["error_class"] == "AttributeError"
    assert details["missing_attribute"] == "get"
    assert "error_detail" not in details  # No traceback exists on a synthetic exception.
    assert "private query content" not in repr(details)


def test_sanitized_retrieval_diagnostic_adds_code_location_not_exception_message():
    from app.services.knowledge_service import sanitized_exception_diagnostics

    try:
        raise AttributeError("sensitive query text and PII", name="unknown_secret_field")
    except AttributeError as exc:
        details = sanitized_exception_diagnostics(exc)
    assert details["error_class"] == "AttributeError"
    assert details["error_detail"].startswith("test_sanitized_retrieval_diagnostic_adds_code_location_not_exception_message:")
    assert "sensitive query text" not in repr(details)
    assert "unknown_secret_field" not in repr(details)


@pytest.mark.asyncio
async def test_plivo_grounding_retries_a_miss_with_verified_tenant_name(monkeypatch):
    from app.api.v1 import plivo as plivo_routes

    tenant_id = uuid.uuid4()
    call = SimpleNamespace(tenant_id=tenant_id, lead_id=None)
    knowledge = [{"content": "VVnT Sequor provides customer analytics", "document_id": "doc-1"}]

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name="VVnT Sequor"))

    search = AsyncMock(side_effect=[[], knowledge])
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)
    result = await plivo_routes._retrieve_plivo_grounded_context(
        call, "company-alias-call", "वीवीएनटी सीक्वोर क्या करता है?",
    )
    assert search.await_count == 2
    assert search.await_args_list[0].args[1] == tenant_id
    assert search.await_args_list[1].args[2] == "VVnT Sequor"
    assert result["knowledge"] == knowledge
    assert result["retrieval_status"] == "relevant_evidence"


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
