import importlib
import importlib.util
import json
import sys
import types
from types import SimpleNamespace
from uuid import uuid4

import pytest


def _install_pipecat_stubs_if_missing():
    if importlib.util.find_spec("pipecat") is not None:
        return

    class Frame:
        def __init__(self, *args, **kwargs):
            if args:
                self.text = args[0]
            self.__dict__.update(kwargs)

    frame_module = types.ModuleType("pipecat.frames.frames")
    for name in ("EndFrame", "InputAudioRawFrame", "InterruptionFrame", "TTSStoppedFrame", "TTSAudioRawFrame", "TTSSpeakFrame", "TranscriptionFrame"):
        setattr(frame_module, name, type(name, (Frame,), {}))
    frame_module.Frame = Frame
    frame_processor_module = types.ModuleType("pipecat.processors.frame_processor")

    class FrameDirection:
        DOWNSTREAM = "downstream"
        UPSTREAM = "upstream"

    class FrameProcessor:
        def __init__(self, *, name=None, **_kwargs):
            self.name = name
            self.pushed_frames = []
        async def process_frame(self, _frame, _direction):
            return None
        async def push_frame(self, frame, _direction):
            self.pushed_frames.append(frame)
        async def cleanup(self):
            return None

    frame_processor_module.FrameDirection = FrameDirection
    frame_processor_module.FrameProcessor = FrameProcessor
    pipeline_module = types.ModuleType("pipecat.pipeline.pipeline")
    pipeline_module.Pipeline = type("Pipeline", (), {"__init__": lambda self, *_args, **_kwargs: None})
    serializer_module = types.ModuleType("pipecat.serializers.plivo")
    serializer_module.PlivoFrameSerializer = type("PlivoFrameSerializer", (), {})
    settings_module = types.ModuleType("pipecat.services.settings")
    settings_module.TTSSettings = type("TTSSettings", (), {})
    tts_module = types.ModuleType("pipecat.services.tts_service")
    tts_module.TTSService = type("TTSService", (FrameProcessor,), {})
    for package_name in ("pipecat", "pipecat.frames", "pipecat.pipeline", "pipecat.processors", "pipecat.serializers", "pipecat.services"):
        package = types.ModuleType(package_name)
        package.__path__ = []
        sys.modules[package_name] = package
    sys.modules.update({
        "pipecat.frames.frames": frame_module,
        "pipecat.pipeline.pipeline": pipeline_module,
        "pipecat.processors.frame_processor": frame_processor_module,
        "pipecat.serializers.plivo": serializer_module,
        "pipecat.services.settings": settings_module,
        "pipecat.services.tts_service": tts_module,
    })


_install_pipecat_stubs_if_missing()
stream = importlib.import_module("app.voice_pipeline.plivo_stream")
config = importlib.import_module("app.core.config")
groq_adapters = importlib.import_module("app.providers.voice.groq_adapters")


def test_roman_hindi_normalization_keeps_canonical_transcript_unchanged():
    canonical = "namaste, main aapko CRM ke baare mein bataungi. \u20b9 1,250. Meeting 3:30 PM."
    spoken = stream.normalize_piper_speech_text(canonical, "hi")
    assert "\u0928\u092e\u0938\u094d\u0924\u0947, \u092e\u0948\u0902 \u0906\u092a\u0915\u094b" in spoken
    assert "\u0938\u0940\u0906\u0930\u090f\u092e" in spoken
    assert "C R M" not in spoken
    assert "\u0930\u0941\u092a\u092f\u0947" in spoken
    assert "\u092c\u091c\u0915\u0930" in spoken and "\u0936\u093e\u092e" in spoken
    assert canonical.endswith("Meeting 3:30 PM.")


def test_do_minute_rahega_and_accidental_vowel_stretch():
    phrase = "Namaste! Kya abhi do minute baat karna theek raaahega?"
    assert stream.normalize_piper_speech_text(phrase, "hinglish") == (
        "\u0928\u092e\u0938\u094d\u0924\u0947! \u0915\u094d\u092f\u093e \u0905\u092d\u0940 \u0926\u094b \u092e\u093f\u0928\u091f \u092c\u093e\u0924 \u0915\u0930\u0928\u093e \u0920\u0940\u0915 \u0930\u0939\u0947\u0917\u093e?"
    )
    assert stream.normalize_piper_speech_text("do this with the API", "hinglish").startswith("do this")


def test_productive_future_and_continuous_inflections_are_pattern_driven():
    spoken = stream.normalize_piper_speech_text("kal vah chalega, hum kaam karenge, aur main sochungi", "hinglish")
    assert spoken == "\u0915\u0932 \u0935\u0939 \u091a\u0932\u0947\u0917\u093e, \u0939\u092e \u0915\u093e\u092e \u0915\u0930\u0947\u0902\u0917\u0947, \u0914\u0930 \u092e\u0948\u0902 \u0938\u094b\u091a\u0942\u0901\u0917\u0940"
    inflections = "rahega rahegi karenge karunga karungi khaega khaegi sochoga sochogi karata karati karte"
    expected = (
        "\u0930\u0939\u0947\u0917\u093e \u0930\u0939\u0947\u0917\u0940 \u0915\u0930\u0947\u0902\u0917\u0947 \u0915\u0930\u0942\u0901\u0917\u093e \u0915\u0930\u0942\u0901\u0917\u0940 "
        "\u0916\u093e\u092f\u0947\u0917\u093e \u0916\u093e\u092f\u0947\u0917\u0940 \u0938\u094b\u091a\u094b\u0917\u093e \u0938\u094b\u091a\u094b\u0917\u0940 "
        "\u0915\u0930\u093e\u0924\u093e \u0915\u0930\u093e\u0924\u0940 \u0915\u0930\u0924\u0947"
    )
    assert stream.normalize_piper_speech_text(inflections, "hi") == expected


def test_english_stays_natural_and_devanagari_is_preserved():
    english = stream.normalize_piper_speech_text("The API handles 50% of requests; we do this later.", "en")
    assert english == "The API handles 50 percent of requests; we do this later."
    hindi = "\u0928\u092e\u0938\u094d\u0924\u0947! \u0915\u094d\u092f\u093e \u0905\u092d\u0940 \u0926\u094b \u092e\u093f\u0928\u091f \u092c\u093e\u0924 \u0915\u0930\u0928\u093e \u0920\u0940\u0915 \u0930\u0939\u0947\u0917\u093e?"
    assert stream.normalize_piper_speech_text(hindi, "hi") == hindi


@pytest.mark.parametrize("language", ["hi", "hinglish"])
def test_hindi_and_hinglish_sentence_spacing_stays_smooth(language):
    phrase = "Namaste!   Kya abhi do minute baat karna theek raaahega ?  Kal main aapko CRM details bhejungi."
    spoken = stream.normalize_piper_speech_text(phrase, language)
    assert spoken == (
        "\u0928\u092e\u0938\u094d\u0924\u0947! \u0915\u094d\u092f\u093e \u0905\u092d\u0940 \u0926\u094b \u092e\u093f\u0928\u091f "
        "\u092c\u093e\u0924 \u0915\u0930\u0928\u093e \u0920\u0940\u0915 \u0930\u0939\u0947\u0917\u093e? \u0915\u0932 "
        "\u092e\u0948\u0902 \u0906\u092a\u0915\u094b \u0938\u0940\u0906\u0930\u090f\u092e details "
        "\u092d\u0947\u091c\u0942\u0901\u0917\u0940."
    )
    assert "  " not in spoken
    assert not __import__("re").search(r"\s+[,.;:!?]", spoken)
    assert "minute baat" not in spoken


def test_greetings_keep_agent_and_company_identity_without_robotic_wording():
    english = stream.greeting_for_language("en", company_name="Example Co")
    hindi = stream.greeting_for_language("hi", company_name="Example Co")
    male_hinglish = stream.greeting_for_language("hinglish", agent_name="Aman", company_name="Example Co", gender="male")
    assert "This is VoxAI calling from Example Co" in english
    assert "Riya" not in english and "VVnT" not in english
    assert "Example Co" in hindi
    assert "\u092c\u094b\u0932 \u0930\u0939\u0940 \u0939\u0942\u0901" in hindi
    assert "Aman" in male_hinglish and "bol raha hoon" in male_hinglish
    assert all("automated voice assistant" not in text.lower() for text in (english, hindi, male_hinglish))


@pytest.mark.parametrize(
    ("language", "expected_prefix"),
    [
        ("en", "Hi Danish! This is"),
        ("hinglish", "Namaste Danish! Main"),
        ("hi", "नमस्ते Danish! मैं"),
    ],
)
def test_greeting_personalizes_lead_and_workspace_across_languages(language, expected_prefix):
    greeting = stream.greeting_for_language(
        language,
        agent_name="Riya",
        company_name="VVnT Sequor",
        spoken_company_name="VVnT Sequor",
        gender="female",
        lead_name="  Danish  ",
    )
    assert greeting.startswith(expected_prefix)
    assert "VVnT Sequor" in greeting
    assert "automated voice assistant" not in greeting.lower()
    spoken = stream.normalize_piper_speech_text(greeting, language)
    assert "Danish" in spoken
    assert "VVnT Sequor" in spoken


@pytest.mark.parametrize("language", ["en", "hi", "hinglish"])
def test_greeting_can_address_aman_without_breaking_language_normalization(language):
    greeting = stream.greeting_for_language(
        language, company_name="VVnT Sequor", lead_name="Aman"
    )
    spoken = stream.normalize_piper_speech_text(greeting, language)
    assert "Aman" in spoken
    assert "VVnT Sequor" in spoken


@pytest.mark.parametrize("lead_name", [None, "", "   ", "None", "Direct Dial 0134"])
@pytest.mark.parametrize("language", ["en", "hi", "hinglish"])
def test_greeting_omits_missing_or_generated_direct_dial_name(lead_name, language):
    greeting = stream.greeting_for_language(
        language,
        company_name="VVnT Sequor",
        lead_name=lead_name,
    )
    spoken = stream.normalize_piper_speech_text(greeting, language)
    assert "None" not in greeting
    assert "Direct Dial" not in greeting
    assert "VVnT Sequor" in greeting
    assert "  " not in spoken
    assert "automated voice assistant" not in greeting.lower()
    expected_start = "Hi! This is" if language == "en" else "नमस्ते! मैं"
    assert spoken.startswith(expected_start)


def test_greeting_sanitizes_lead_name_without_mutating_source_value():
    canonical_name = "Danish\n<script>alert(1)</script>"
    greeting = stream.greeting_for_language(
        "en", company_name="VVnT Sequor", lead_name=canonical_name
    )
    assert greeting.startswith("Hi! This is")
    assert canonical_name == "Danish\n<script>alert(1)</script>"


def test_tenant_voice_profiles_do_not_fall_through_to_another_tenant(monkeypatch):
    tenant_a, tenant_b = uuid4(), uuid4()
    monkeypatch.setattr(config.settings, "VOICE_AGENT_PROFILES_JSON", json.dumps({str(tenant_a): {
        "agent_name": "Ananya", "gender": "female", "spoken_company_name": "Example Company"
    }}))
    profile_a = config.voice_profile_for_tenant(tenant_a, "Tenant A Ltd")
    profile_b = config.voice_profile_for_tenant(tenant_b, "Tenant B Ltd")
    assert profile_a["agent_name"] == "Ananya" and profile_a["company_name"] == "Tenant A Ltd"
    assert profile_b["agent_name"] == "VoxAI" and profile_b["company_name"] == "Tenant B Ltd"


class _FakeStream:
    def __init__(self, text):
        self.text = text
    def __aiter__(self):
        async def chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=self.text, tool_calls=None))])
        return chunks()
    async def close(self):
        return None


class _FakeCompletions:
    def __init__(self, response):
        self.response = response
    async def create(self, **_kwargs):
        return _FakeStream(self.response)


class _FakeClient:
    def __init__(self, response="The service costs 49 dollars per month."):
        self.chat = SimpleNamespace(completions=_FakeCompletions(response))


@pytest.mark.asyncio
async def test_groq_does_not_speak_business_claims_without_retrieved_evidence():
    processor = groq_adapters.GroqStreamingLLMProcessor(call_id="offline-test", client=_FakeClient())
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "How much does the service cost?"})
    queries = []
    async def no_evidence(query):
        queries.append(query)
        return {"knowledge": [], "call_context": {}}
    processor.configure_grounding_provider(no_evidence)
    await processor._stream_response(groq_adapters.FrameDirection.DOWNSTREAM)
    assert len(queries) == 1
    assert "I don't have verified business information" in processor.pushed_frames[-1].text
    assert "49 dollars" not in processor.pushed_frames[-1].text


@pytest.mark.asyncio
async def test_groq_rejects_ungrounded_stream_even_when_related_evidence_exists():
    processor = groq_adapters.GroqStreamingLLMProcessor(
        call_id="offline-test", client=_FakeClient("The service costs 49 dollars per month.")
    )
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "Tell me about support."})

    async def related_but_not_supporting(_query):
        return {"knowledge": [{"content": "Support is available Monday to Friday.", "score": 0.9}], "call_context": {}}

    processor.configure_grounding_provider(related_but_not_supporting)
    await processor._stream_response(groq_adapters.FrameDirection.DOWNSTREAM)

    assert len(processor.pushed_frames) == 1
    assert processor.pushed_frames[0].text == processor._out_of_scope_response()
    assert "49 dollars" not in processor.pushed_frames[0].text


@pytest.mark.asyncio
async def test_groq_allows_only_a_verbatim_span_from_retrieved_evidence():
    supported_text = "Support is available Monday to Friday."
    processor = groq_adapters.GroqStreamingLLMProcessor(
        call_id="offline-test", client=_FakeClient(supported_text)
    )
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "When is support available?"})

    async def matching_evidence(_query):
        return {"knowledge": [{"content": supported_text, "score": 0.9}], "call_context": {}}

    processor.configure_grounding_provider(matching_evidence)
    await processor._stream_response(groq_adapters.FrameDirection.DOWNSTREAM)

    assert [frame.text for frame in processor.pushed_frames] == [supported_text]


@pytest.mark.asyncio
async def test_groq_releases_supported_clause_before_stream_finishes():
    import asyncio

    clause = "Support is available Monday to Friday."
    release_seen = asyncio.Event()
    continue_stream = asyncio.Event()

    class _PausedStream:
        def __aiter__(self):
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=clause, tool_calls=None))])
                release_seen.set()
                await continue_stream.wait()
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" More details soon.", tool_calls=None))])
            return chunks()
        async def close(self):
            return None

    class _PausedCompletions:
        async def create(self, **_kwargs):
            return _PausedStream()

    processor = groq_adapters.GroqStreamingLLMProcessor(call_id="offline-test", client=SimpleNamespace(
        chat=SimpleNamespace(completions=_PausedCompletions())
    ))
    processor._messages.append({"role": "user", "content": "When is support available?"})

    async def matching_evidence(_query):
        return {"knowledge": [{"content": clause, "score": 0.9}], "call_context": {}}

    processor.configure_grounding_provider(matching_evidence)
    task = __import__("asyncio").create_task(processor._stream_response(groq_adapters.FrameDirection.DOWNSTREAM))
    await asyncio.wait_for(release_seen.wait(), timeout=1)
    assert [frame.text for frame in processor.pushed_frames] == [clause]
    continue_stream.set()
    await task
    assert [frame.text for frame in processor.pushed_frames] == [clause]


def test_abstention_varies_after_previous_matching_abstention():
    processor = groq_adapters.GroqStreamingLLMProcessor(call_id="offline-test", client=_FakeClient())
    processor._messages.append({"role": "assistant", "content": processor._out_of_scope_response()})
    processor._messages.append({"role": "user", "content": "What is the price?"})
    assert processor._out_of_scope_response() != processor._messages[-2]["content"]


@pytest.mark.asyncio
async def test_groq_retrieval_failure_abstains_instead_of_using_model_reply():
    processor = groq_adapters.GroqStreamingLLMProcessor(
        call_id="offline-test", client=_FakeClient("Our premium plan costs 49 dollars.")
    )
    processor._turn_language = "en"
    processor._messages.append({"role": "user", "content": "What does the plan cost?"})

    async def failed_retrieval(_query):
        raise RuntimeError("offline mocked retrieval failure")

    processor.configure_grounding_provider(failed_retrieval)
    await processor._stream_response(groq_adapters.FrameDirection.DOWNSTREAM)

    assert len(processor.pushed_frames) == 1
    assert processor.pushed_frames[0].text == processor._out_of_scope_response()
    assert "49 dollars" not in processor.pushed_frames[0].text


def test_grounding_filter_rejects_low_relevance_and_accepts_scored_evidence():
    assert groq_adapters.GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "weak evidence", "score": 0.29}, {"content": "", "score": 0.9},
    ]) == []
    assert groq_adapters.GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "relevant evidence", "score": 0.35},
    ])[0]["content"] == "relevant evidence"


def test_no_evidence_clarification_cannot_smuggle_in_a_business_claim():
    allow = groq_adapters.GroqStreamingLLMProcessor._can_speak_without_knowledge
    assert allow("Tell me more about that", "Which service do you mean?")
    assert not allow("Tell me more about that", "We offer cloud migration; which service do you mean?")
    assert not allow("What does it cost?", "The plan costs 49 dollars, which plan do you mean?")
