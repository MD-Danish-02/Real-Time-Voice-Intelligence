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
    for name in (
        "EndFrame", "InputAudioRawFrame", "InterruptionFrame", "TTSStoppedFrame",
        "TTSAudioRawFrame", "TTSSpeakFrame", "TranscriptionFrame",
    ):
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

    packages = (
        "pipecat", "pipecat.frames", "pipecat.pipeline", "pipecat.processors",
        "pipecat.serializers", "pipecat.services",
    )
    for package_name in packages:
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


def test_roman_hindi_hinglish_currency_abbreviation_and_phone_normalization():
    canonical = "namaste, main aapko CRM ke baare mein bataungi. ₹ 1,250. Meeting 3:30 PM. Call +91 98765 43210."

    spoken = stream.normalize_piper_speech_text(canonical, "hi")

    assert "नमस्ते" in spoken
    assert "मैं आपको" in spoken
    assert "सी आर एम" in spoken
    assert "रुपये" in spoken
    assert "बजकर" in spoken and "शाम" in spoken
    assert "नौ एक नौ आठ सात छह पाँच चार तीन दो एक शून्य" in spoken
    assert canonical == "namaste, main aapko CRM ke baare mein bataungi. ₹ 1,250. Meeting 3:30 PM. Call +91 98765 43210."


def test_english_tts_normalization_keeps_technical_terms_readable():
    spoken = stream.normalize_piper_speech_text("The API handles 50% of requests.", "en")
    assert spoken == "The A P I handles 50 percent of requests."


def test_greetings_disclose_automation_and_do_not_leak_a_tenant_persona():
    english = stream.greeting_for_language("en", company_name="Example Co")
    hindi = stream.greeting_for_language("hi", company_name="Example Co")
    male_hinglish = stream.greeting_for_language(
        "hinglish", agent_name="Aman", company_name="Example Co", gender="male"
    )

    assert "automated voice assistant" in english
    assert "Example Co" in english
    assert "Riya" not in english and "VVnT" not in english
    assert "automated voice assistant" in hindi
    assert "बोल रही हूँ" in hindi
    assert "Aman" in male_hinglish and "bol raha hoon" in male_hinglish


def test_tenant_voice_profiles_do_not_fall_through_to_another_tenant(monkeypatch):
    tenant_a, tenant_b = uuid4(), uuid4()
    monkeypatch.setattr(
        config.settings,
        "VOICE_AGENT_PROFILES_JSON",
        json.dumps({str(tenant_a): {
            "agent_name": "Ananya", "gender": "female", "spoken_company_name": "Example Company"
        }}),
    )

    profile_a = config.voice_profile_for_tenant(tenant_a, "Tenant A Ltd")
    profile_b = config.voice_profile_for_tenant(tenant_b, "Tenant B Ltd")

    assert profile_a["agent_name"] == "Ananya"
    assert profile_a["company_name"] == "Tenant A Ltd"
    assert profile_a["spoken_company_name"] == "Example Company"
    assert profile_b["agent_name"] == "VoxAI"
    assert profile_b["company_name"] == "Tenant B Ltd"
    assert profile_b["spoken_company_name"] == "Tenant B Ltd"


class _FakeStream:
    def __init__(self, text):
        self.text = text

    def __aiter__(self):
        async def chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content=self.text, tool_calls=None)
            )])
        return chunks()

    async def close(self):
        return None


class _FakeCompletions:
    async def create(self, **_kwargs):
        return _FakeStream("The service costs 49 dollars per month.")


class _FakeClient:
    def __init__(self):
        self.chat = SimpleNamespace(completions=_FakeCompletions())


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


def test_grounding_filter_rejects_low_relevance_and_accepts_scored_evidence():
    assert groq_adapters.GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "weak evidence", "score": 0.29},
        {"content": "", "score": 0.9},
    ]) == []
    assert groq_adapters.GroqStreamingLLMProcessor._usable_grounding_items([
        {"content": "relevant evidence", "score": 0.35},
    ])[0]["content"] == "relevant evidence"
