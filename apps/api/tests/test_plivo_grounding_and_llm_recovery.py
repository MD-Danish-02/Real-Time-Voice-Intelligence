"""Offline regression tests for Plivo grounding retrieval and Groq LLM turn recovery."""
import asyncio
import math
import uuid
from collections import UserDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection

from app.api.v1 import plivo as plivo_routes
from app.providers.voice import groq_adapters
from app.providers.voice.groq_adapters import GroqStreamingLLMProcessor
from app.services import knowledge_service


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def __aiter__(self):
        async def generate():
            for text in self._chunks:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])

        return generate()

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_retrieve_plivo_grounded_context_handles_call_and_row_shapes_without_attribute_error(
    monkeypatch,
):
    tenant_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    company_name = f"Tenant-{uuid.uuid4().hex[:6]}"
    lead_name = f"Caller-{uuid.uuid4().hex[:6]}"
    fact = f"{company_name} offers automated workflows."

    class ContextDB:
        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: {"name": company_name})
            if self.calls == 2:
                return SimpleNamespace(scalar_one_or_none=lambda: {"timezone": "Asia/Kolkata"})
            return SimpleNamespace(
                scalar_one_or_none=lambda: {
                    "name": lead_name,
                    "company": company_name,
                    "crm_status": "new",
                }
            )

    search = AsyncMock(return_value=[{"content": fact, "score": 0.9, "document_id": "doc-1"}])
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)

    # Mapping call object + non-string query should not raise AttributeError.
    result = await plivo_routes._retrieve_plivo_grounded_context(
        {"tenant_id": tenant_id, "lead_id": lead_id}, "call-dict", None
    )
    assert result["retrieval_status"] == "relevant_evidence"
    assert result["lead_context_status"] == "available"
    assert result["call_context"]["company_name"] == company_name
    assert result["call_context"]["timezone"] == "Asia/Kolkata"
    assert result["call_context"]["lead"]["name"] == lead_name
    assert search.await_count == 1
    assert search.await_args_list[0].args[1] == tenant_id
    assert search.await_args_list[0].args[2] == ""

    # None or missing tenant fails closed safely without raising AttributeError.
    none_result = await plivo_routes._retrieve_plivo_grounded_context(None, "call-none", "pricing")
    assert none_result == {
        "call_context": {},
        "knowledge": [],
        "retrieval_status": "no_relevant_evidence",
        "lead_context_status": "not_linked",
    }


def test_groq_female_persona_normalization_handles_all_hindi_and_hinglish_patterns():
    llm = GroqStreamingLLMProcessor(call_id="female-regex-check", client=object())
    llm.configure_call_identity(agent_name="Persona", gender="female", company_name="RuntimeOrg")

    repaired = llm._normalize_persona_gender(
        "\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u092f\u093e\u0964 "
        "\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u092f\u093e/\u0917\u0908\u0964 "
        "\u092e\u0948\u0902 \u092a\u093e \u0930\u0939\u093e/\u0930\u0939\u0940 \u0939\u0942\u0901\u0964 "
        "\u092e\u0948\u0902 \u092c\u0924\u093e\u090a\u0901\u0917\u093e\u0964 Main madad karunga."
    )
    assert "\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u0908\u0964" in repaired
    assert "\u092e\u0948\u0902 \u092a\u093e \u0930\u0939\u0940 \u0939\u0942\u0901\u0964" in repaired
    assert "\u092e\u0948\u0902 \u092c\u0924\u093e\u090a\u0901\u0917\u0940\u0964" in repaired
    assert "Main madad karungi." in repaired
    assert llm._normalize_persona_gender(None) == ""


@pytest.mark.asyncio
async def test_groq_feminine_stream_turn_completes_without_pattern_error_or_technical_loop():
    reply = "\u091c\u0940, \u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u092f\u093e\u0964 \u0915\u0948\u0938\u0947 \u092e\u0926\u0926 \u0915\u0930\u0942\u0901?"
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_FakeStream([reply])))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="female-stream-ok", client=client)
    llm.configure_call_identity(agent_name="Agent", gender="female", company_name="RuntimeOrg")
    llm._turn_language = "hi"
    llm._messages.append({"role": "user", "content": "Namaste"})
    llm.configure_grounding_provider(AsyncMock(return_value={"knowledge": [], "call_context": {}}))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 1
    assert "\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u0908" in spoken[0]
    assert "technical issue" not in spoken[0].lower()
    assert "\u0924\u0915\u0928\u0940\u0915\u0940 \u0926\u093f\u0915\u094d\u0915\u0924" not in spoken[0]


@pytest.mark.asyncio
async def test_groq_retrieval_failure_with_non_http_llm_error_abstains_without_technical_loop(monkeypatch):
    class NonHttpStreamError(RuntimeError):
        status_code = None

    logged_errors = []
    monkeypatch.setattr(
        groq_adapters.logger,
        "error",
        lambda event, **kwargs: logged_errors.append((event, kwargs)),
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(side_effect=NonHttpStreamError("secret raw prompt text")))
        ),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="retrieval-and-llm-fail", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Who is the founder of this organization?"})
    llm.configure_grounding_provider(
        AsyncMock(side_effect=AttributeError("sensitive db error", name="tenant_id"))
    )
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 1
    assert "verified" in spoken[0].lower() or "reliable answer" in spoken[0].lower()
    assert "technical issue" not in spoken[0].lower()
    assert logged_errors and logged_errors[0][0] == "groq_llm_response_failed"
    assert logged_errors[0][1]["http_status"] is None
    assert "secret raw prompt text" not in repr(logged_errors)
    assert "Who is the founder" not in repr(logged_errors)


@pytest.mark.asyncio
async def test_groq_consecutive_non_http_errors_avoid_identical_technical_issue_loop():
    class NonHttpTransportError(RuntimeError):
        status_code = None

    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    side_effect=[
                        NonHttpTransportError("drop-1"),
                        NonHttpTransportError("drop-2"),
                    ]
                )
            )
        ),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="consecutive-non-http", client=client)
    llm._turn_language = "en"
    llm.push_frame = AsyncMock()

    llm._messages.append({"role": "user", "content": "Hello there"})
    await llm._stream_response(FrameDirection.DOWNSTREAM)
    llm._messages.append({"role": "user", "content": "Can you repeat that?"})
    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 2
    assert spoken[0] != spoken[1]


@pytest.mark.asyncio
async def test_knowledge_search_accepts_tuple_mapping_rows_and_preserves_tenant_processed_scope(monkeypatch):
    tenant_id = uuid.uuid4()
    seen = {}

    class Rows:
        def all(self):
            return (
                UserDict({
                    "content": "Verified dynamic service overview.",
                    "semantic_similarity": 0.85,
                    "title": "Overview",
                    "document_id": "doc-tuple-1",
                }),
            )

    class Result:
        def mappings(self):
            return Rows()

    class DB:
        async def execute(self, statement, params):
            seen["sql"] = str(statement)
            seen["params"] = params
            return Result()

    monkeypatch.setattr(knowledge_service, "embed_text", lambda _text: [0.0] * 384)
    hits = await knowledge_service.search_knowledge(DB(), tenant_id, "service overview", top_k=3)
    assert len(hits) == 1
    assert hits[0]["document_id"] == "doc-tuple-1"
    assert "kc.tenant_id = :tenant_id" in seen["sql"]
    assert "kd.tenant_id = :tenant_id" in seen["sql"]
    assert "kd.status = :processed_status" in seen["sql"]
    assert seen["params"]["tenant_id"] == str(tenant_id)
    assert seen["params"]["processed_status"] == "processed"


def test_usable_grounding_items_preserves_valid_lexical_scores_and_rejects_noise():
    hits = [
        {"content": "Valid lower-lexical hit", "score": 0.22, "document_id": "doc-1"},
        {"content": "Too weak noise", "score": 0.10, "document_id": "doc-2"},
        {"content": "Invalid NaN score", "score": math.nan, "document_id": "doc-3"},
        {"content": "   ", "score": 0.95, "document_id": "doc-4"},
    ]
    usable = GroqStreamingLLMProcessor._usable_grounding_items(hits)
    assert [item["document_id"] for item in usable] == ["doc-1"]


@pytest.mark.asyncio
async def test_plivo_grounding_skips_duplicate_search_and_reuses_per_call_context_cache(monkeypatch):
    tenant_id = uuid.uuid4()
    company_name = f"Org-{uuid.uuid4().hex[:6]}"
    snapshot = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id, lead_id=None)
    session_opens = 0

    class DB:
        async def __aenter__(self):
            nonlocal session_opens
            session_opens += 1
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name=company_name))

    search = AsyncMock(
        return_value=[{"content": f"{company_name} service details.", "score": 0.42, "document_id": "d-1"}]
    )
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", DB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)

    first = await plivo_routes._retrieve_plivo_grounded_context(snapshot, "cache-call", "service details")
    second = await plivo_routes._retrieve_plivo_grounded_context(snapshot, "cache-call", "more details")

    assert first["retrieval_status"] == "relevant_evidence"
    assert second["retrieval_status"] == "relevant_evidence"
    assert search.await_count == 2  # Exactly 1 search per turn (no duplicate retry).
    # Turn 1 opens context_db + knowledge_db (2); Turn 2 reuses cached context and opens knowledge_db only (1).
    assert session_opens == 3


@pytest.mark.parametrize(
    "spoken_name",
    ["VVNT Secure", "विवी एंटी सिक्यूर", "विविएटी सेक्यूर", "विवी अंटी सेक्यूर"],
)
def test_runtime_tenant_identity_phonetics_match_brand_asr_variants(spoken_name):
    assert knowledge_service.query_mentions_phonetic_identity(spoken_name, "VVnT SeQuor")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spoken_name",
    ["VVNT Secure", "विवी एंटी सिक्यूर", "विविएटी सेक्यूर", "विवी अंटी सेक्यूर"],
)
async def test_plivo_expands_only_runtime_tenant_brand_variant_for_grounding(monkeypatch, spoken_name):
    tenant_id = uuid.uuid4()
    company_name = "VVnT SeQuor"

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name=company_name))

    source_id = str(uuid.uuid4())
    search = AsyncMock(return_value=[{
        "content": f"{company_name} leadership, office location, and services are described in this tenant source.",
        "score": 0.82,
        "document_id": source_id,
    }])
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)
    grounded = await plivo_routes._retrieve_plivo_grounded_context(
        SimpleNamespace(tenant_id=tenant_id, lead_id=None),
        "brand-variant-call",
        f"Who founded {spoken_name}?",
    )

    assert search.await_count == 1
    assert search.await_args.args[1] == tenant_id
    assert search.await_args.args[2].startswith(f"{company_name} ")
    assert "Who founded" in search.await_args.args[2]
    assert grounded["retrieval_status"] == "relevant_evidence"
    assert grounded["knowledge"][0]["document_id"] == source_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "Can I know about your current company location?",
        "Who is the founder of your company?",
    ],
)
async def test_plivo_adds_resolved_tenant_context_to_location_and_founder_queries(monkeypatch, query):
    tenant_id = uuid.uuid4()
    company_name = f"RuntimeTenant-{uuid.uuid4().hex[:6]}"

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name=company_name))

    source_id = str(uuid.uuid4())
    search = AsyncMock(return_value=[{
        "content": f"Verified company fact for {company_name}.",
        "score": 0.82,
        "document_id": source_id,
    }])
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)

    grounded = await plivo_routes._retrieve_plivo_grounded_context(
        SimpleNamespace(tenant_id=tenant_id, lead_id=None),
        "tenant-context-call",
        query,
    )

    assert search.await_count == 1
    assert search.await_args.args[1] == tenant_id
    assert search.await_args.args[2] == f"{company_name} {query}"
    assert grounded["retrieval_status"] == "relevant_evidence"
    assert grounded["knowledge"][0]["document_id"] == source_id


@pytest.mark.asyncio
async def test_plivo_leadership_query_retains_all_separately_chunked_verified_people(monkeypatch):
    tenant_id = uuid.uuid4()
    company_name = f"RuntimeTenant-{uuid.uuid4().hex[:6]}"
    chunks = [
        {"content": "Source states a co-founder is Person Alpha with title Title Alpha.", "score": 0.72, "document_id": "doc-a"},
        {"content": "Source states a co-founder is Person Beta with title Title Beta.", "score": 0.69, "document_id": "doc-b"},
    ]

    class ContextDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name=company_name))

    search = AsyncMock(return_value=chunks)
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", ContextDB)
    monkeypatch.setattr(knowledge_service, "search_knowledge", search)

    result = await plivo_routes._retrieve_plivo_grounded_context(
        SimpleNamespace(tenant_id=tenant_id, lead_id=None), "all-founders-call",
        "Who are the founder and co-founders of your company?",
    )

    assert search.await_args.kwargs["top_k"] == 10
    assert [item["document_id"] for item in result["knowledge"]] == ["doc-a", "doc-b"]
    assert "Person Alpha" in result["knowledge"][0]["content"]
    assert "Person Beta" in result["knowledge"][1]["content"]


def test_verbatim_support_accepts_cross_script_hindi_and_hinglish_kb_answers_without_allowing_guesses():
    org = f"Orchid-{uuid.uuid4().hex[:4]}"
    founder_first = "Meera"
    founder_last = "Iyer"
    evidence = [{
        "content": (
            f"{org} was founded by {founder_first} {founder_last} and provides "
            "voice automation and analytics on web and mobile platforms."
        ),
        "score": 0.5,
    }]
    # Cross-script Hindi answer with lead-in acknowledgement and Devanagari danda.
    hindi_services = (
        "\u091c\u0940, \u092f\u0939 \u0915\u0902\u092a\u0928\u0940 \u0935\u0947\u092c "
        "\u0914\u0930 \u092e\u094b\u092c\u093e\u0907\u0932 \u092a\u094d\u0932\u0947\u091f\u092b\u0949\u0930\u094d\u092e "
        "\u092a\u0930 \u0935\u0949\u0907\u0938 \u0911\u091f\u094b\u092e\u0947\u0936\u0928 "
        "\u0914\u0930 \u090f\u0928\u093e\u0932\u093f\u091f\u093f\u0915\u094d\u0938 \u0938\u0947\u0935\u093e\u090f\u0901 \u0926\u0947\u0924\u0940 \u0939\u0948\u0964"
    )
    hindi_founder = (
        f"\u091c\u0940, {org} \u0915\u0940 \u0938\u094d\u0925\u093e\u092a\u0928\u093e "
        "\u092e\u0940\u0930\u093e \u0905\u092f\u094d\u092f\u0930 \u0928\u0947 \u0915\u0940 \u0925\u0940\u0964"
    )
    english_lead_in = f"Yes, {org} offers voice automation and analytics on web and mobile platforms."
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(hindi_services, evidence, {})
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(hindi_founder, evidence, {})
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(english_lead_in, evidence, {})

    # Ungrounded claims and pure filler must still be rejected.
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported(
        f"{org} offers voice automation, and guarantees 24 hour onsite repair.", evidence, {}
    )
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported("Yes, sure.", evidence, {})


@pytest.mark.asyncio
async def test_groq_429_rate_limit_retries_with_bounded_backoff_and_respects_large_retry_after(monkeypatch):
    class RateLimit429(Exception):
        status_code = 429

        def __init__(self, retry_after=None):
            super().__init__("rate limited")
            self.response = SimpleNamespace(headers={"retry-after": retry_after} if retry_after is not None else {})

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(groq_adapters.asyncio, "sleep", fake_sleep)

    create = AsyncMock(side_effect=[RateLimit429("0.4"), _FakeStream(["Namaste, main madad kar sakti hoon."])])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())
    llm = GroqStreamingLLMProcessor(call_id="retry-429", client=client)
    llm._turn_language = "hi"
    llm._messages.append({"role": "user", "content": "Namaste"})
    llm.configure_grounding_provider(AsyncMock(return_value={"knowledge": [], "call_context": {}}))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    assert create.await_count == 2
    assert sleeps == [0.4]
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == ["Namaste, main madad kar sakti hoon."]

    # Huge Retry-After (60s) must NOT sleep and stall an interactive call.
    sleeps.clear()
    slow_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=RateLimit429("60")))),
        close=AsyncMock(),
    )
    llm_fast_fail = GroqStreamingLLMProcessor(call_id="retry-429-huge", client=slow_client)
    llm_fast_fail._turn_language = "en"
    llm_fast_fail._messages.append({"role": "user", "content": "Hello"})
    llm_fast_fail.push_frame = AsyncMock()

    await llm_fast_fail._stream_response(FrameDirection.DOWNSTREAM)
    assert sleeps == []
    spoken_fail = [call.args[0].text for call in llm_fast_fail.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken_fail) == 1


@pytest.mark.asyncio
async def test_groq_grounding_timeout_degrades_safely_and_cancellation_aborts_cleanly(monkeypatch):
    logged_cancelled = []
    monkeypatch.setattr(
        groq_adapters.logger,
        "info",
        lambda event, **kwargs: logged_cancelled.append((event, kwargs)) if event == "groq_llm_response_cancelled" else None,
    )

    async def slow_retrieval(_query):
        await asyncio.sleep(0.2)
        return {"knowledge": [], "call_context": {}}

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_FakeStream(["Unsupported guess."])))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="slow-grounding", client=client)
    llm._GROUNDING_TIMEOUT_SECONDS = 0.02
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "What services do you provide?"})
    llm.configure_grounding_provider(slow_retrieval)
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 1
    assert "verified" in spoken[0].lower() or "reliable answer" in spoken[0].lower()

    # Cancellation during stream/backoff raises CancelledError cleanly with diagnostics.
    entered = asyncio.Event()

    async def cancel_retrieval(_query):
        entered.set()
        await asyncio.sleep(5)
        return {"knowledge": [], "call_context": {}}

    llm_cancel = GroqStreamingLLMProcessor(call_id="cancel-grounding", client=client)
    llm_cancel._messages.append({"role": "user", "content": "Tell me pricing"})
    llm_cancel.configure_grounding_provider(cancel_retrieval)
    llm_cancel.push_frame = AsyncMock()
    task = asyncio.create_task(llm_cancel._stream_response(FrameDirection.DOWNSTREAM))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert logged_cancelled and logged_cancelled[-1][1]["response_chars"] == 0
    assert logged_cancelled[-1][1]["first_token_received"] is False


@pytest.mark.asyncio
async def test_colloquial_founder_website_and_platform_queries_retrieve_tenant_processed_kb(monkeypatch):
    tenant_id = uuid.uuid4()
    org = f"Tenant-{uuid.uuid4().hex[:5]}"
    founder = f"Leader-{uuid.uuid4().hex[:5]}"
    chunk = f"{org} was founded by {founder} and offers workflow automation on web and mobile."

    class Rows:
        def all(self):
            return [{
                "content": chunk,
                "semantic_similarity": 0.42,
                "title": "Overview",
                "document_id": "doc-founder",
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
    for query in (
        "founder ka naam kya hai",
        "website par kya services details hain",
        "what platforms are supported",
        "company ke owner kaun hain",
    ):
        hits = await knowledge_service.search_knowledge(DB(), tenant_id, query, top_k=5)
        assert hits and hits[0]["document_id"] == "doc-founder"


def test_verbatim_support_allows_natural_conversational_followup_with_kb_answer():
    org = f"Org-{uuid.uuid4().hex[:4]}"
    evidence = [{"content": f"{org} provides automated voice outreach on web and mobile.", "score": 0.7}]
    natural = f"{org} provides automated voice outreach on web and mobile. Would you like to hear how it works?"
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(natural, evidence, {})
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported(
        f"{org} provides automated voice outreach, and guarantees 24 hour onsite repair.", evidence, {}
    )


@pytest.mark.asyncio
async def test_groq_whisper_stt_anchors_prompt_and_recovers_urdu_script_to_devanagari():
    from app.providers.voice.groq_adapters import GroqWhisperSTTProcessor

    requests = []

    async def create_transcription(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            return SimpleNamespace(text="\u0645\u062c\u06be\u06d2 \u0633\u0631\u0648\u0633 \u062c\u0639\u0627\u0646\u0646\u06cc \u06c1\u06d2", language="ur")
        return SimpleNamespace(text="\u092e\u0941\u091d\u0947 \u0938\u0930\u094d\u0935\u093f\u0938 \u091c\u093e\u0928\u0928\u0940 \u0939\u0948\u0964", language="hi")

    client = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=SimpleNamespace(create=AsyncMock(side_effect=create_transcription))),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="urdu-recovery", client=client, vad=SimpleNamespace())
    stt.language = None
    stt.configure_call_context(company_name="RuntimeCo", lead_name="Amir", default_language="hi")
    stt.push_frame = AsyncMock()

    await stt._transcribe(b"\x01\x00" * 320, FrameDirection.DOWNSTREAM)

    assert len(requests) == 2
    assert "language" not in requests[0]
    assert "devanagari" in requests[0]["prompt"].lower()
    assert requests[1]["language"] == "hi"
    emitted = stt.push_frame.await_args.args[0]
    assert emitted.text == "\u092e\u0941\u091d\u0947 \u0938\u0930\u094d\u0935\u093f\u0938 \u091c\u093e\u0928\u0928\u0940 \u0939\u0948\u0964"
    assert not any("\u0600" <= ch <= "\u06ff" for ch in emitted.text)


@pytest.mark.asyncio
async def test_piper_tts_strips_markdown_normalizes_dashes_and_transliterates_hindi_english():
    from app.voice_pipeline.plivo_stream import (
        PiperPipecatTTSService,
        clean_spoken_markdown_and_dashes,
        normalize_piper_speech_text,
    )

    sample = "**Overview**\n- Real\u2011time **voice** automation \u2014 built for B2B & ERP platforms."
    cleaned = clean_spoken_markdown_and_dashes(sample)
    assert "**" not in cleaned
    assert "\u2011" not in cleaned and "\u2014" not in cleaned
    assert "Real time" in cleaned

    class FakeVoice:
        def __init__(self):
            self.config = SimpleNamespace(sample_rate=16000)
            self.synthesized = []

        def synthesize(self, text):
            self.synthesized.append(text)
            yield SimpleNamespace(audio_int16_bytes=b"\x01\x00" * 160)

    hi_voice = FakeVoice()
    en_voice = FakeVoice()
    tts = PiperPipecatTTSService({"hi": hi_voice, "en": en_voice}, call_id="tts-clean", language="hi")
    dynamic_company = f"ApexCloud"
    tts.proper_names = (dynamic_company,)

    spoken_text = f"**{dynamic_company}** \u2013 cloud\u2011based **automation** & ERP services."
    frames = [frame async for frame in tts.run_tts(spoken_text, "ctx-1")]
    assert frames and hi_voice.synthesized
    synthesized = hi_voice.synthesized[0]
    assert "**" not in synthesized
    assert "\u2011" not in synthesized and "\u2013" not in synthesized
    # No raw English tokens remain to trigger eSpeak garbling on the Hindi voice.
    assert not any("a" <= ch.lower() <= "z" for ch in synthesized)

    # Default normalize_piper_speech_text still strips Markdown/dashes while preserving proper_names.
    default_norm = normalize_piper_speech_text(f"**{dynamic_company}** \u2014 overview", "hi", proper_names=(dynamic_company,))
    assert "**" not in default_norm and "\u2014" not in default_norm and dynamic_company in default_norm


@pytest.mark.asyncio
async def test_groq_llm_strips_markdown_and_keeps_long_non_streamed_replies_concise():
    long_markdown = (
        "**First sentence** covers core capability cleanly.\n"
        "- **Second sentence** covers platform reach \u2014 web and mobile.\n"
        "- Third detail adds an unnecessary long website menu dump with lots of extra clauses.\n"
        "- Fourth detail adds even more unnecessary text beyond two concise phone sentences for the caller."
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_FakeStream([long_markdown])))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="concise-clean", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Hello"})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 1
    assert "**" not in spoken[0] and "\u2014" not in spoken[0]
    assert "Third detail" not in spoken[0]
    assert "First sentence" in spoken[0]


@pytest.mark.asyncio
async def test_noisy_garbled_stt_and_context_dilution_retrieve_tenant_kb_cleanly():
    tenant_id = uuid.uuid4()
    brand = f"NovaOrbit-{uuid.uuid4().hex[:4]}"
    history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Tell me about pricing and support hours"},
        {"role": "assistant", "content": "We offer flexible plans during business hours."},
        {"role": "user", "content": "Engineering workbench. What the meaning of engineering workbench on your website?"},
    ]
    standalone_query = knowledge_service.build_contextual_retrieval_query(history)
    assert standalone_query == "Engineering workbench. What the meaning of engineering workbench on your website?"
    assert "Recent conversation context:" not in standalone_query

    short_follow = knowledge_service.build_contextual_retrieval_query(
        history[:-1] + [{"role": "user", "content": "Its pricing?"}]
    )
    assert "Recent conversation context:" in short_follow
    assert "Follow-up question: Its pricing?" in short_follow

    for noisy in (
        "Engineering workbench. What the meaning of engineering workbench on your website?",
        "reach location",
        "\u0935\u0947\u092c\u0938\u093e\u0907\u0915, \u092a\u094d\u0932\u0947\u0915\u094d\u0938\u092b\u0949\u0930\u094d\u092e, \u0915\u0941\u0923-\u0915\u0941\u0923 \u0938\u0947 \u0939\u0948\u0902",
    ):
        assert GroqStreamingLLMProcessor._requires_business_grounding(noisy) is True

    doc_services = uuid.uuid4()
    doc_workbench = uuid.uuid4()
    doc_location = uuid.uuid4()
    rows = [
        (
            doc_services,
            f"{brand} provides cloud services across web and mobile platforms for enterprise teams.",
            1,
            {"section": "services"},
            f"{brand} Overview",
            "website",
            f"https://example.invalid/{brand.lower()}",
            {"title": "Services"},
        ),
        (
            doc_workbench,
            "Our Engineering Work Bench accelerates testing, telemetry, and release automation for product teams.",
            2,
            {"section": "workbench"},
            "Engineering Workbench",
            "website",
            f"https://example.invalid/{brand.lower()}/workbench",
            {"title": "Workbench"},
        ),
        (
            doc_location,
            f"{brand} office location is Tech Park Tower, Bengaluru.",
            3,
            {"section": "office"},
            "Locations",
            "website",
            f"https://example.invalid/{brand.lower()}/contact",
            {"title": "Locations"},
        ),
    ]

    class FallbackDB:
        def __init__(self):
            self.executed_sql: list[str] = []

        async def execute(self, stmt):
            self.executed_sql.append(str(stmt))
            # First narrow SQL query returns 0 rows (simulating cross-script/garbled token miss);
            # second tenant+processed fallback returns scoped candidate chunks.
            if len(self.executed_sql) % 2 == 1:
                return SimpleNamespace(all=lambda: [])
            return SimpleNamespace(all=lambda: rows)

    db = FallbackDB()
    for query, expected_doc in (
        ("\u092a\u094d\u0930\u0935\u0940\u0938\u0947\u0938 \u092c\u0924\u093e\u0907\u090f", doc_services),
        ("\u0935\u0947\u092c\u0938\u093e\u0907\u0915, \u092a\u094d\u0932\u0947\u0915\u094d\u0938\u092b\u0949\u0930\u094d\u092e, \u0915\u0941\u0923-\u0915\u0941\u0923 \u0938\u0947 \u0939\u0948\u0902", doc_services),
        ("Engineering workbench. What the meaning of engineering workbench on your website?", doc_workbench),
        ("Nova reach location", doc_location),
    ):
        hits = await knowledge_service.search_knowledge(db, tenant_id, query, top_k=5, similarity_threshold=0.30)
        assert hits, f"Expected KB hits for noisy query: {query}"
        assert any(hit["document_id"] == str(expected_doc) and hit["score"] >= 0.30 for hit in hits)
        assert all("processed" in sql for sql in db.executed_sql[-2:])


def test_clean_spoken_strips_special_chars_and_deduplicates_without_corrupting_times_or_hindi():
    from app.voice_pipeline.plivo_stream import clean_spoken_markdown_and_dashes, normalize_piper_speech_text

    assert clean_spoken_markdown_and_dashes("Services: cloud/mobile ~ fast | ✓") == "Services, cloud mobile fast"
    assert clean_spoken_markdown_and_dashes("AI & Cloud workflows") == "AI and Cloud workflows"
    assert clean_spoken_markdown_and_dashes("\u0938\u0947\u0935\u093e & \u0938\u092a\u094b\u0930\u094d\u091f") == "\u0938\u0947\u0935\u093e \u0914\u0930 \u0938\u092a\u094b\u0930\u094d\u091f"
    assert clean_spoken_markdown_and_dashes(
        "\u092f\u0939 \u092f\u0939 \u0938\u0939\u093e\u092f\u0924\u093e \u092a\u094d\u0930\u0926\u093e\u0928 \u0915\u0930\u0924\u093e \u0939\u0948\u0964 \u0915\u0930\u0924\u093e \u0939\u0948\u0964"
    ) == "\u092f\u0939 \u0938\u0939\u093e\u092f\u0924\u093e \u092a\u094d\u0930\u0926\u093e\u0928 \u0915\u0930\u0924\u093e \u0939\u0948\u0964"
    assert clean_spoken_markdown_and_dashes("We offer the the plan. We offer the the plan.") == "We offer the plan."
    assert clean_spoken_markdown_and_dashes("2026-12-01 18:00:00 and 10:30 AM and 24/7") == "2026-12-01 18:00:00 and 10:30 AM and 24/7"
    assert clean_spoken_markdown_and_dashes("\u0915\u094c\u0928-\u0915\u094c\u0928 \u0938\u0940 \u0938\u0947\u0935\u093e\u090f\u0901 \u0927\u0940\u0930\u0947-\u0927\u0940\u0930\u0947?") == "\u0915\u094c\u0928-\u0915\u094c\u0928 \u0938\u0940 \u0938\u0947\u0935\u093e\u090f\u0901 \u0927\u0940\u0930\u0947-\u0927\u0940\u0930\u0947?"

    hindi_tts = normalize_piper_speech_text("B2B & ERP: cloud/mobile 10:30 AM", "hi", phonetic_english=True)
    assert "\u0914\u0930" in hindi_tts
    assert not any(sym in hindi_tts for sym in ("&", "/", ":"))
    assert not any("a" <= ch.lower() <= "z" for ch in hindi_tts)


@pytest.mark.asyncio
async def test_mid_stream_failure_after_early_speech_and_urdu_429_recovery():
    class FailingMidStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="We help teams ship faster. "))])
                raise RuntimeError("transient connection drop")

            return generate()

        async def close(self):
            self.closed = True

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=FailingMidStream()))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="mid-stream", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Hello"})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    tts_texts = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert tts_texts == ["We help teams ship faster."]
    assert llm._messages[-1] == {"role": "assistant", "content": "We help teams ship faster."}

    from app.providers.voice.groq_adapters import GroqWhisperSTTProcessor

    original_sleep = asyncio.sleep
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        await original_sleep(0)

    attempts = 0

    async def fake_transcribe(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return SimpleNamespace(text="\u0633\u0631\u0648\u0633 \u0628\u062a\u0627\u0626\u06cc\u06ba", language="ur")
        if attempts == 2:
            err = RuntimeError("rate limit")
            err.status_code = 429
            raise err
        return SimpleNamespace(text="\u0938\u0947\u0935\u093e \u092c\u0924\u093e\u090f\u0902\u0964", language="hi")

    stt_client = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=SimpleNamespace(create=AsyncMock(side_effect=fake_transcribe))),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="urdu-429", client=stt_client, vad=SimpleNamespace())
    stt.push_frame = AsyncMock()
    prev_sleep = groq_adapters.asyncio.sleep
    groq_adapters.asyncio.sleep = fake_sleep
    try:
        await stt._transcribe(b"\x01\x00" * 320, FrameDirection.DOWNSTREAM)
    finally:
        groq_adapters.asyncio.sleep = prev_sleep

    assert attempts == 3 and len(sleeps) == 1
    assert stt.push_frame.await_args.args[0].text == "\u0938\u0947\u0935\u093e \u092c\u0924\u093e\u090f\u0902\u0964"


@pytest.mark.asyncio
async def test_grounding_payload_caps_knowledge_sources_to_budget():
    import json as _json

    captured_requests = []

    async def capture_create(**kwargs):
        captured_requests.append(kwargs)
        return _FakeStream(["SyntheticBrand supports cloud and voice workflows cleanly."])

    chunks = [
        {
            "document_id": str(uuid.uuid4()),
            "document_title": f"Doc {idx}",
            "source_type": "website",
            "content": (f"SyntheticBrand cloud and voice workflows section {idx} " * 20)[:800],
            "score": 0.9 - idx * 0.05,
        }
        for idx in range(8)
    ]

    llm = GroqStreamingLLMProcessor(
        call_id="cap-sources",
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=capture_create))), close=AsyncMock()),
    )
    llm.configure_grounding_provider(
        AsyncMock(return_value={"knowledge": chunks, "call_context": {"company_name": "SyntheticBrand"}}),
        default_language="en",
    )
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "What services does SyntheticBrand offer?"})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    assert len(captured_requests) == 1
    system_grounding = captured_requests[0]["messages"][1]["content"]
    payload = _json.loads(system_grounding.split("AUTHORITATIVE CONTEXT:\n", 1)[1])
    assert len(payload["knowledge_sources"]) <= 5
    assert sum(len(item["content"]) for item in payload["knowledge_sources"]) <= 3200
    assert any(
        isinstance(call.args[0], TTSSpeakFrame) and "SyntheticBrand" in call.args[0].text
        for call in llm.push_frame.await_args_list
    )
