"""Offline protocol and adapter tests for the disabled-by-default Plivo stream path."""
import base64
import asyncio
import hashlib
import hmac
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
from starlette.requests import Request
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    TTSStoppedFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.serializers.plivo import PlivoFrameSerializer

from app.api.v1 import plivo as plivo_routes
from app.core.config import settings
from app.core import signing as signing_module
from app.core.signing import call_webhook_signature, verify_call_webhook_signature, verify_plivo_websocket_signature
from app.models.enums import CallStatus
from app.voice_pipeline.plivo_stream import (
    PiperPipecatTTSService,
    PlivoCallActionProcessor,
    PlivoHangupRequestedFrame,
    MockLLMProcessor,
    MockSTTProcessor,
    CallTranscriptCaptureProcessor,
    VoxAIPlivoFrameSerializer,
    StreamAdapterConfigurationError,
    _configured_processor,
    _load_adapter_factory,
    build_plivo_pipeline,
    greeting_for_language,
    normalize_lead_name,
    normalize_piper_speech_text,
    repair_mojibake_text,
    validate_stream_adapter_configuration,
    validate_start_event,
)
from app.voice_pipeline.plivo_stream_security import (
    CALL_MAPPING_TTL_SECONDS,
    PLIVO_NONCE_TTL_SECONDS,
    STREAM_CLAIM_TTL_SECONDS,
    PlivoStreamState,
)


def test_stream_answer_xml_is_secure_bidirectional_mulaw(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    xml_text = plivo_routes.build_plivo_stream_answer_xml(call_id)
    from xml.etree import ElementTree

    root = ElementTree.fromstring(xml_text)
    stream = root.find("Stream")
    assert root.tag == "Response"
    assert stream is not None
    assert stream.attrib == {
        "bidirectional": "true",
        "keepCallAlive": "true",
        "contentType": "audio/x-mulaw;rate=8000",
    }
    assert stream.text == plivo_routes.build_plivo_stream_websocket_url(call_id)
    assert stream.text.startswith("wss://voice.example.test/api/v1/plivo/stream/")
    assert f"sig=" in stream.text


def test_plivo_greetings_use_configured_riya_feminine_persona_and_allow_male_override():
    english = greeting_for_language("en", agent_name="Riya")
    hinglish = greeting_for_language("hinglish", agent_name="Riya")
    hindi = greeting_for_language("hi", agent_name="Riya")

    assert "Riya" in english
    assert "\u0930\u093f\u092f\u093e, your organization se bol rahi hoon" in hinglish
    assert "\u0930\u093f\u092f\u093e" in hindi
    assert "\u0930\u093f\u092f\u093e" in hindi
    assert "\u092c\u094b\u0932 \u0930\u0939\u0940 \u0939\u0942\u0901" in hindi
    assert "Rohan, your organization se bol raha hoon" in greeting_for_language(
        "hinglish", agent_name="Rohan", gender="male"
    )


@pytest.mark.parametrize("language,service_terms,permission", [
    ("en", ("assessment", "implementation", "managed services", "AI", "cybersecurity", "compliance"), "Do you have two minutes"),
    ("hinglish", ("assessment", "implementation", "managed services", "AI", "cybersecurity", "compliance"), "Kya abhi do minute"),
    ("hi", ("असेसमेंट", "इम्प्लीमेंटेशन", "मैनेज्ड सर्विसेज़", "AI", "साइबर सुरक्षा", "कंप्लायंस"), "क्या अभी"),
])
def test_outbound_service_first_greeting_keeps_identity_permission_and_inbound_separate(
    monkeypatch, language, service_terms, permission,
):
    monkeypatch.setattr(settings, "VOICE_COMPANY_NAME", "VVnT SeQuor")
    greeting = greeting_for_language(language, agent_name="Riya", company_name="VVnT SeQuor", lead_name="Caller")
    assert "VVnT SeQuor" in greeting and "Caller" in greeting
    # The opening stays brief; assessment/implementation detail belongs after permission.
    assert all(term in greeting for term in service_terms[-3:])
    assert len(greeting.split()) < 55
    assert permission in greeting and greeting.index(service_terms[-3]) < greeting.index(permission)
    inbound = greeting_for_language(language, agent_name="Riya", company_name="VVnT SeQuor", direction="inbound")
    assert not any(term in inbound for term in service_terms)
    custom = greeting_for_language(language, agent_name="Custom", company_name="Other Organization")
    assert not any(term in custom for term in service_terms)


def test_inbound_greeting_does_not_assume_stored_caller_name_and_asks_neutrally():
    greeting = greeting_for_language(
        "hi", agent_name="Riya", company_name="VVnT SeQuor",
        spoken_company_name="VVnT SeQuor", gender="female",
        lead_name="Existing Record Name", direction="inbound",
    )
    assert "Existing Record Name" not in greeting
    assert "\u0930\u093f\u092f\u093e" in greeting and "VVnT SeQuor" in greeting
    assert "\u0928\u093e\u092e" in greeting
    assert "\u0930\u093f\u092f\u093e" in greeting
    assert "क्या मदद कर सकती हूँ?" in greeting


def test_hindi_greeting_transliterates_only_riya_and_preserves_custom_agent_names():
    outbound = greeting_for_language("hi", agent_name="rIyA")
    inbound = greeting_for_language("hi", agent_name="Riya", direction="inbound")
    custom = greeting_for_language("hi", agent_name="Aarav")
    english = greeting_for_language("en", agent_name="Riya")

    assert "\u0930\u093f\u092f\u093e" in outbound
    assert "\u0930\u093f\u092f\u093e" in inbound
    assert "Aarav" in custom
    assert "Riya" in english


@pytest.mark.parametrize(
    ("raw_name", "expected_name"),
    [
        ("  Maya   Patel  ", "Maya Patel"),
        (" <b>Maya</b> @ Patel!! ", "Maya Patel"),
        ("  John O'Connor!! ", "John O'Connor"),
        ("A.   R. Rahman", "A. R. Rahman"),
        ("Danish", "Danish"),
        ("Aarav", "Aarav"),
        ("  Zo\u00eb   Martin-Smith  ", "Zo\u00eb Martin-Smith"),
        ("डॉ. आरव मेहता", "डॉ. आरव मेहता"),
        ("  Ana Mar\u00eda Garc\u00eda  ", "Ana Mar\u00eda Garc\u00eda"),
        ("李 小龍", "李 小龍"),
    ],
)
@pytest.mark.parametrize("language", ["hinglish", "hi", "en"])
def test_plivo_dynamic_lead_names_are_normalized_for_greetings_and_tts(
    raw_name, expected_name, language
):
    normalized_name = normalize_lead_name(raw_name)
    assert normalized_name == expected_name
    greeting = greeting_for_language(
        language,
        lead_name=raw_name,
        company_name="VVnT Sequor",
        spoken_company_name="VVnT Sequor",
    )
    assert expected_name in greeting
    assert f"{expected_name}!" in greeting
    assert "\ufffd" not in greeting

    voice = "en_US-kristin-medium" if language == "en" else "hi_IN-priyamvada-medium"
    speech = normalize_piper_speech_text(
        greeting,
        voice,
        proper_names=(raw_name, "VVnT Sequor"),
        phonetic_english=(language != "en"),
    )
    if language == "en" or not expected_name.isascii():
        assert expected_name in speech
    else:
        assert expected_name not in speech
        assert any("\u0900" <= char <= "\u097f" for char in speech)
    assert "Denis" not in speech
    if language == "en":
        assert "V V N T Sequor" in speech
    else:
        assert "VVnT Sequor" not in speech
    assert "\ufffd" not in speech


@pytest.mark.parametrize(
    "lead_name",
    [None, "", "   ", "Direct Dial", "<unknown>", "{{lead_name}}", "[customer name]", "null", "N/A"],
)
@pytest.mark.parametrize("language", ["hinglish", "hi", "en"])
def test_plivo_opening_greeting_omits_missing_or_placeholder_lead_names(lead_name, language):
    assert normalize_lead_name(lead_name) == ""
    greeting = greeting_for_language(language, lead_name=lead_name)
    assert "Direct Dial" not in greeting
    assert "unknown" not in greeting.casefold()


@pytest.mark.asyncio
async def test_model_hangup_action_waits_for_tts_stopped_frame():
    hangup = AsyncMock()
    processor = PlivoCallActionProcessor(call_id="call-1", hangup_handler=hangup)
    processor.push_frame = AsyncMock()

    await processor.process_frame(
        PlivoHangupRequestedFrame(reason="conversation_complete"),
        FrameDirection.DOWNSTREAM,
    )
    hangup.assert_not_awaited()

    stopped = TTSStoppedFrame(context_id="closing")
    await processor.process_frame(stopped, FrameDirection.DOWNSTREAM)

    hangup.assert_awaited_once_with("conversation_complete")
    processor.push_frame.assert_awaited_once_with(stopped, FrameDirection.DOWNSTREAM)


@pytest.mark.asyncio
async def test_interruption_cancels_queued_hangup_and_keeps_conversation_open():
    hangup = AsyncMock()
    processor = PlivoCallActionProcessor(call_id="interrupted-closing", hangup_handler=hangup)
    processor.push_frame = AsyncMock()
    processor._start_interruption = AsyncMock()
    processor.stop_all_metrics = AsyncMock()

    await processor.process_frame(
        PlivoHangupRequestedFrame(reason="conversation_complete"),
        FrameDirection.DOWNSTREAM,
    )
    interruption = InterruptionFrame()
    await processor.process_frame(interruption, FrameDirection.DOWNSTREAM)
    await processor.process_frame(
        TTSStoppedFrame(context_id="closing"), FrameDirection.DOWNSTREAM
    )

    hangup.assert_not_awaited()
    forwarded = [call.args[0] for call in processor.push_frame.await_args_list]
    assert forwarded[0] is interruption
    assert isinstance(forwarded[1], TTSStoppedFrame)


@pytest.mark.asyncio
async def test_post_call_two_sided_enqueue_is_idempotent_and_skips_empty_transcripts(monkeypatch):
    call_id = uuid.uuid4()
    call = SimpleNamespace(id=call_id, status=CallStatus.COMPLETED.value)
    event = SimpleNamespace(payload_json=json.dumps([
        {"speaker": "customer", "text": "Can you call tomorrow?", "started_at_ms": 100},
        {"speaker": "ai", "text": "Certainly.", "started_at_ms": 200},
    ]))

    class FakeDB:
        async def __aenter__(self):
            self.responses = []
            call_result = MagicMock()
            call_result.scalar_one_or_none.return_value = call
            event_result = MagicMock()
            event_result.scalars.return_value.first.return_value = event
            analysis_result = MagicMock()
            analysis_result.scalar_one_or_none.return_value = None
            self.responses = [call_result, event_result, analysis_result]
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return self.responses.pop(0)

    class FakeRedis:
        def __init__(self):
            self.keys = set()

        async def set(self, key, _value, *, ex, nx):
            assert ex == 24 * 60 * 60 and nx is True
            if key in self.keys:
                return None
            self.keys.add(key)
            return True

        async def delete(self, key):
            self.keys.discard(key)

    fake_redis = FakeRedis()
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", FakeDB)
    import app.core.redis as redis_module
    monkeypatch.setattr(redis_module, "get_redis", lambda: fake_redis)
    from app.workers import tasks as worker_tasks
    enqueue = MagicMock()
    monkeypatch.setattr(worker_tasks.process_plivo_post_call_pipeline, "delay", enqueue)

    assert await plivo_routes._enqueue_plivo_post_call_if_ready(call_id) is True
    assert await plivo_routes._enqueue_plivo_post_call_if_ready(call_id) is False
    enqueue.assert_called_once_with(str(call_id))

    event.payload_json = "[]"
    assert await plivo_routes._enqueue_plivo_post_call_if_ready(call_id) is False
    enqueue.assert_called_once_with(str(call_id))


@pytest.mark.asyncio
async def test_structured_callback_action_persists_call_scoped_callback(monkeypatch):
    call_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id,
        tenant_id=tenant_id,
        lead_id=lead_id,
        telephony_provider="plivo",
        status=CallStatus.IN_PROGRESS.value,
    )
    rules = SimpleNamespace(callback_enabled=True, timezone="Asia/Kolkata")
    call_state = SimpleNamespace(callback_at=None, calling_status="calling")
    call_result = MagicMock()
    call_result.scalar_one_or_none.return_value = call
    rules_result = MagicMock()
    rules_result.scalar_one_or_none.return_value = rules
    state_result = MagicMock()
    state_result.scalar_one_or_none.return_value = call_state
    existing_result = MagicMock()
    existing_result.scalars.return_value.first.return_value = None

    class FakeDB:
        def __init__(self):
            self.responses = [call_result, rules_result, state_result, existing_result]
            self.added = []
            self.commit = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return self.responses.pop(0)

        def add(self, value):
            self.added.append(value)

    db = FakeDB()
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", lambda: db)

    result = await plivo_routes._schedule_plivo_callback(
        str(call_id),
        callback_at_iso="2027-12-01T15:30:00+05:30",
        reason="caller requested later contact",
    )

    assert result["scheduled"] is True
    assert len(db.added) == 1
    callback = db.added[0]
    assert callback.call_id == call_id
    assert callback.lead_id == lead_id
    assert callback.tenant_id == tenant_id
    assert callback.callback_at.isoformat() == "2027-12-01T10:00:00+00:00"
    assert call_state.callback_at == callback.callback_at
    assert call_state.calling_status == "callback_scheduled"
    db.commit.assert_awaited_once()


def test_generated_stream_url_signature_verifies_and_tampering_fails(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(settings, "JWT_SECRET", "synthetic-test-only-secret")

    stream_url = plivo_routes.build_plivo_stream_websocket_url(call_id)
    signature = stream_url.partition("?sig=")[2]

    assert signature == call_webhook_signature(call_id)
    assert verify_call_webhook_signature(call_id, signature)
    assert not verify_call_webhook_signature(call_id, signature + "tampered")


def test_stream_answer_xml_rejects_non_https_backend(monkeypatch):
    monkeypatch.setattr(settings, "BACKEND_URL", "http://localhost:8001")
    with pytest.raises(ValueError, match="public HTTPS"):
        plivo_routes.build_plivo_stream_answer_xml(uuid.uuid4())


def test_live_pipeline_requires_configured_processors_instead_of_protocol_mocks(monkeypatch):
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_MODE", "mock")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "mock")
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_STT", False)
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", False)
    with pytest.raises(RuntimeError, match="configured STT and LLM FrameProcessor adapters"):
        build_plivo_pipeline(
            MagicMock(), call_id="call-1", piper_voices={"hi": object(), "en": object()}
        )


@pytest.mark.parametrize("adapter_path", ["", "missing-separator", ":factory", "module:", " module:factory"])
def test_adapter_factory_path_validation_fails_closed(adapter_path):
    with pytest.raises(StreamAdapterConfigurationError, match="STT adapter"):
        _load_adapter_factory(adapter_path, stage="STT")


def test_adapter_factory_import_and_lookup_errors_are_safe_and_stage_specific(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    def missing_module(_name):
        raise ModuleNotFoundError("synthetic import failure")

    monkeypatch.setattr(stream_module.importlib, "import_module", missing_module)
    with pytest.raises(StreamAdapterConfigurationError, match="module could not be imported") as error:
        _load_adapter_factory("private_adapter:make_stt", stage="STT")
    assert error.value.stage == "STT"
    assert error.value.error_type == "ModuleNotFoundError"
    assert "synthetic import failure" not in str(error.value)

    monkeypatch.setattr(stream_module.importlib, "import_module", lambda _name: SimpleNamespace())
    with pytest.raises(StreamAdapterConfigurationError, match="factory was not found"):
        _load_adapter_factory("private_adapter:make_stt", stage="STT")
    monkeypatch.setattr(
        stream_module.importlib,
        "import_module",
        lambda _name: SimpleNamespace(make_stt=object()),
    )
    with pytest.raises(StreamAdapterConfigurationError, match="factory is not callable"):
        _load_adapter_factory("private_adapter:make_stt", stage="STT")


def test_adapter_factory_initialization_and_processor_type_fail_closed(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    monkeypatch.setattr(
        stream_module,
        "_load_adapter_factory",
        lambda *_args, **_kwargs: lambda **_factory_kwargs: (_ for _ in ()).throw(ValueError("secret details")),
    )
    with pytest.raises(StreamAdapterConfigurationError, match="factory initialization failed") as error:
        _configured_processor("private_adapter:make_stt", call_id="call-1", stage="STT")
    assert error.value.error_type == "ValueError"
    assert "secret details" not in str(error.value)

    monkeypatch.setattr(stream_module, "_load_adapter_factory", lambda *_args, **_kwargs: lambda **_kwargs: object())
    with pytest.raises(StreamAdapterConfigurationError, match="must return a Pipecat FrameProcessor"):
        _configured_processor("private_adapter:make_stt", call_id="call-1", stage="STT")


def test_importable_adapter_factory_receives_call_identity(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    received = {}

    class AdapterProcessor(FrameProcessor):
        pass

    def make_processor(*, call_id):
        received["call_id"] = call_id
        return AdapterProcessor(name="configured-stt")

    monkeypatch.setattr(
        stream_module.importlib,
        "import_module",
        lambda module_name: SimpleNamespace(make_processor=make_processor)
        if module_name == "configured_adapters"
        else None,
    )
    processor = _configured_processor(
        "configured_adapters:make_processor", call_id="call-42", stage="STT"
    )

    assert isinstance(processor, AdapterProcessor)
    assert received == {"call_id": "call-42"}


def test_live_adapter_configuration_requires_explicit_hosted_opt_in_and_factories(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_STT", False)
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", False)
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_ADAPTER", "")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_ADAPTER", "test_adapters:make_llm")
    with pytest.raises(RuntimeError, match="PLIVO_STREAM_USE_HOSTED_STT=true"):
        validate_stream_adapter_configuration()

    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_STT", True)
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", True)
    with pytest.raises(StreamAdapterConfigurationError, match="STT adapter requires"):
        validate_stream_adapter_configuration()

    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_ADAPTER", "test_adapters:make_stt")
    monkeypatch.setattr(
        stream_module.importlib,
        "import_module",
        lambda module_name: SimpleNamespace(
            make_stt=lambda **kwargs: FrameProcessor(),
            make_llm=lambda **kwargs: FrameProcessor(),
        )
        if module_name == "test_adapters"
        else None,
    )
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_ADAPTER", "test_adapters:make_llm")
    validate_stream_adapter_configuration()


def test_pipeline_adapter_hooks_accept_explicit_pipecat_processors(monkeypatch):
    import app.voice_pipeline.plivo_stream as stream_module

    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_STT", False)
    monkeypatch.setattr(settings, "PLIVO_STREAM_USE_HOSTED_LLM", False)
    class ConfiguredProcessor(FrameProcessor):
        def configure_call_context(self, **kwargs):
            self.call_context = kwargs

        def configure_grounding_provider(self, _provider, **_kwargs):
            self.grounding_provider_configured = True

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    stt = ConfiguredProcessor(name="configured-stt")
    llm = ConfiguredProcessor(name="configured-llm")
    transport = SimpleNamespace(input=lambda: MagicMock(), output=lambda: MagicMock())
    captured = {}
    monkeypatch.setattr(stream_module, "Pipeline", lambda frames: captured.setdefault("frames", frames))

    pipeline, selected_stt, selected_llm, tts, transcript = build_plivo_pipeline(
        transport,
        call_id="call-1",
        piper_voices={"hi": object(), "en": object()},
        agent_name="Riya",
        company_name="VVnT Sequor",
        spoken_company_name="Vee Vee en tee Sequor",
        lead_name="  Maya Patel  ",
        stt_processor=stt,
        llm_processor=llm,
        grounding_provider=lambda _text: {"knowledge": [], "call_context": {}},
    )

    assert pipeline is captured["frames"]
    assert selected_stt is stt and selected_llm is llm
    assert stt.call_context["company_name"] == "VVnT Sequor"
    assert stt.call_context["lead_name"] == "Maya Patel"
    assert pipeline[1] is stt and pipeline[4] is llm
    assert isinstance(pipeline[2], stream_module.TranscriptionLanguageRouter)
    assert isinstance(pipeline[3], CallTranscriptCaptureProcessor)
    assert isinstance(pipeline[5], CallTranscriptCaptureProcessor)
    assert pipeline[3].segments is transcript.segments is pipeline[5].segments
    assert isinstance(tts, PiperPipecatTTSService)
    assert "Maya Patel" in tts.proper_names
    assert tts.language_state is pipeline[2].state
    assert tts.proper_names == (
        "Maya Patel", "VVnT Sequor", "Vee Vee en tee Sequor", "Riya"
    )
    assert isinstance(transcript, CallTranscriptCaptureProcessor)


@pytest.mark.asyncio
async def test_stt_language_updates_per_call_piper_voice_routing():
    from app.voice_pipeline.plivo_stream import TranscriptionLanguageRouter, TranscriptionLanguageState
    from app.providers.voice.tts.piper import voice_id_for_language

    assert voice_id_for_language("hi") == "hi_IN-priyamvada-medium"
    assert voice_id_for_language("hinglish") == "hi_IN-priyamvada-medium"
    assert voice_id_for_language("en") == "en_US-kristin-medium"

    state = TranscriptionLanguageState()
    router = TranscriptionLanguageRouter(state, call_id="call-language")
    router.push_frame = AsyncMock()

    await router.process_frame(
        TranscriptionFrame(
            text="नमस्ते",
            user_id="call-language",
            timestamp="now",
            language="hi",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    voices = {"hi": FakePiperVoice(), "en": FakePiperVoice()}
    tts = PiperPipecatTTSService(
        voices,
        call_id="call-language",
        language_state=state,
    )
    assert tts._voice_key_for_text("आपका स्वागत है।") == "hi"

    await router.process_frame(
        TranscriptionFrame(
            text="Hello",
            user_id="call-language",
            timestamp="now",
            language="en",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    # A single ambiguous English word does not switch a Hindi conversation.
    assert state.language == "hi"

    await router.process_frame(
        TranscriptionFrame(
            text="Could you please speak in English from now on?",
            user_id="call-language",
            timestamp="now",
            language="hi",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert state.language == "en"
    assert tts._voice_key_for_text("Welcome.") == "en"

    # Whisper can label Roman Hindi/Hinglish or a language-switch request as
    # English. Text intent/script must move the state back to the Hindi voice.
    await router.process_frame(
        TranscriptionFrame(
            text="Could you speak Hindi?",
            user_id="call-language",
            timestamp="now",
            language="en",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert state.language == "hi"
    assert tts._voice_key_for_text("Aap mujhe bataiye.") == "hi"
    frames = [frame async for frame in tts.run_tts("Aap mujhe bataiye.", "hindi-reply")]
    assert frames and voices["hi"].synthesized == ["आप मुझे बताइए."]
    assert voices["en"].synthesized == []

    await router.process_frame(
        TranscriptionFrame(
            text="Please continue in Hinglish",
            user_id="call-language",
            timestamp="now",
            language="en",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert state.language == "hi"
    assert tts._voice_key_for_text("Haan, main aapki help karta hoon.") == "hi"

    await router.process_frame(
        TranscriptionFrame(
            text="Please switch back to English",
            user_id="call-language",
            timestamp="now",
            language="hi",
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert state.language == "en"
    assert tts._voice_key_for_text("That sounds good.") == "en"

    await router.process_frame(
        TranscriptionFrame(
            text="Haan, mujhe bataiye",
            user_id="call-language",
            timestamp="now",
            language=None,
            finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert state.language == "hi"
    assert tts._voice_key_for_text("Aapki baat samajh gaya.") == "hi"


def test_piper_speech_normalization_keeps_transcript_separate_and_pronounces_hinglish():
    from app.voice_pipeline.plivo_stream import normalize_piper_speech_text

    canonical_text = "Namaste Riya, main aapko VVnT SeQuor ki pricing bataungi. \u20b9500 on 2026-11-25."
    speech_text = normalize_piper_speech_text(
        canonical_text, "hi", proper_names=("Riya", "VVnT SeQuor"), phonetic_english=True
    )

    assert "\u0928\u092e\u0938\u094d\u0924\u0947" in speech_text
    assert "\u092e\u0948\u0902 \u0906\u092a\u0915\u094b" in speech_text
    assert "Riya" not in speech_text and "VVnT SeQuor" not in speech_text
    assert "\u0930\u0941\u092a\u092f\u0947" in speech_text
    assert "\u096b\u0966\u0966" in speech_text
    assert "\u0968\u0966\u0968\u096c-\u0967\u0967-\u0968\u096b" in speech_text
    assert "\u00e0\u00a4" not in speech_text
    assert canonical_text.startswith("Namaste Riya")
    assert "\u092a\u094d\u0930\u093e\u0907\u0938\u093f\u0902\u0917" in speech_text


def test_dynamic_multiword_names_and_company_are_prepared_as_hindi_speech():
    spoken = normalize_piper_speech_text(
        "Parveen Kumar Arora and Bhawna Narula from VVnT SeQuor can help.",
        "hi_IN-priyamvada-medium",
        proper_names=("Parveen Kumar Arora", "Bhawna Narula", "VVnT SeQuor"),
        phonetic_english=True,
    )
    assert "Parveen Kumar Arora" not in spoken
    assert "Bhawna Narula" not in spoken
    assert "VVnT SeQuor" not in spoken
    assert not any(marker in spoken for marker in ("(", ")", "**", "__"))
    assert any("\u0900" <= char <= "\u097f" for char in spoken)


def test_speech_text_repairs_common_mojibake_without_changing_valid_unicode():
    source = "I'm here; don't worry, VVnT Sequor's team said you'd be fine. नमस्ते।"
    broken = "ІГÇÖm here; donÇÖt worry, VVnT SequorÇÖs team said yourÇÖd be fine. नमस्ते।"
    assert repair_mojibake_text(broken) == "I’m here; don’t worry, VVnT Sequor’s team said you’d be fine. नमस्ते।"
    assert normalize_piper_speech_text(source, "en_US-kristin-medium") == source.replace("VVnT Sequor", "V V N T Sequor")
    assert "नमस्ते" in normalize_piper_speech_text("ΓÇÖनमस्ते", "hi_IN-priyamvada-medium")


def test_speech_prep_keeps_email_and_cleans_acronym_punctuation_for_tts_only():
    canonical = "We follow GDPR), VAPT, DPDPA, ISO, and VNC. Email privacy.team@example.com."
    speech = normalize_piper_speech_text(canonical, "en")
    assert "GDPR)," not in speech
    assert "G D P R" in speech and "V A P T" in speech and "D P D P A" in speech
    assert "I S O" in speech and "V N C" in speech
    assert "privacy.team@example.com" in speech
    assert canonical.startswith("We follow GDPR),")


def test_tts_cleanup_removes_duplicate_sentences_and_unnatural_symbol_runs():
    from app.voice_pipeline.plivo_stream import clean_spoken_markdown_and_dashes

    cleaned = clean_spoken_markdown_and_dashes(
        "\u0939\u092e \u0938\u0947\u0935\u093e \u0926\u0947\u0924\u0947 \u0939\u0948\u0902\u0964 "
        "\u0939\u092e \u0938\u0947\u0935\u093e \u0926\u0947\u0924\u0947 \u0939\u0948\u0902\u0964 "
        "Website: platform & support"
    )
    assert cleaned.count("\u0939\u092e \u0938\u0947\u0935\u093e \u0926\u0947\u0924\u0947 \u0939\u0948\u0902") == 1
    assert "Website" in cleaned and "platform" in cleaned and "support" in cleaned
    assert ":" not in cleaned and "&" not in cleaned
    assert "(\u092c\u093e\u0924\u091a\u0940\u0924 \u0938\u092e\u093e\u092a\u094d\u0924)" not in clean_spoken_markdown_and_dashes(
        "Thank you. (\u092c\u093e\u0924\u091a\u0940\u0924 \u0938\u092e\u093e\u092a\u094d\u0924)"
    )
    assert "Thank you." in clean_spoken_markdown_and_dashes("Thank you. (\u092c\u093e\u0924\u091a\u0940\u0924 \u0938\u092e\u093e\u092a\u094d\u0924)")


@pytest.mark.asyncio
async def test_piper_ignores_empty_speak_frames_without_creating_audio_context():
    voices = {"hi": FakePiperVoice(), "en": FakePiperVoice()}
    service = PiperPipecatTTSService(voices, call_id="empty-tts", language="hi")
    service.push_frame = AsyncMock()

    await service.process_frame(TTSSpeakFrame(" \t\n "), FrameDirection.DOWNSTREAM)

    assert not service._tts_contexts
    service.push_frame.assert_not_awaited()
    assert voices["hi"].synthesized == []
    assert voices["en"].synthesized == []


@pytest.mark.asyncio
async def test_piper_context_outcome_suppresses_only_contexts_without_synthesis():
    class SilentPiperVoice(FakePiperVoice):
        def synthesize(self, text):
            self.synthesized.append(text)
            return iter(())

    service = PiperPipecatTTSService(
        {"hi": SilentPiperVoice(), "en": FakePiperVoice()},
        call_id="no-spurious-tts-error", language="hi",
    )
    service.push_error = AsyncMock()

    await service._record_context_audio_outcome("unrequested-context", False)
    service.push_error.assert_not_awaited()

    frames = [frame async for frame in service.run_tts("Namaste", "empty-piper-context")]
    assert frames == []
    await service._record_context_audio_outcome("empty-piper-context", False)
    service.push_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_piper_audio_context_completion_does_not_emit_empty_audio_error():
    service = PiperPipecatTTSService(
        {"hi": FakePiperVoice(), "en": FakePiperVoice()},
        call_id="audio-context-complete", language="hi",
    )
    service.push_error = AsyncMock()
    frames = [frame async for frame in service.run_tts("Namaste", "audio-context")]
    assert any(isinstance(frame, TTSAudioRawFrame) for frame in frames)

    await service._record_context_audio_outcome("audio-context", True)
    service.push_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_piper_cancelled_empty_context_is_suppressed_as_expected():
    service = PiperPipecatTTSService(
        {"hi": FakePiperVoice(), "en": FakePiperVoice()},
        call_id="cancelled-context", language="hi",
    )
    service.push_error = AsyncMock()
    service._piper_contexts.add("cancelled-context-id")
    service._piper_contexts.discard("cancelled-context-id")

    await service._record_context_audio_outcome("cancelled-context-id", False)

    service.push_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_transcript_capture_records_real_stt_and_assistant_text_frames():
    capture = CallTranscriptCaptureProcessor(call_id="call-1")
    capture.push_frame = AsyncMock()
    await capture.process_frame(
        TranscriptionFrame(text="Namaste", user_id="call-1", timestamp="now", finalized=True),
        FrameDirection.DOWNSTREAM,
    )
    await capture.process_frame(TTSSpeakFrame("Hello, this is Rohan."), FrameDirection.DOWNSTREAM)

    assert [segment["speaker"] for segment in capture.segments] == ["customer", "ai"]
    assert [segment["text"] for segment in capture.segments] == ["Namaste", "Hello, this is Rohan."]
    assert capture.push_frame.await_count == 2


@pytest.mark.asyncio
async def test_transcript_capture_checkpoints_each_finalized_turn_without_blocking_forwarding():
    persist = AsyncMock()
    capture = CallTranscriptCaptureProcessor(call_id="call-checkpoint", persist_callback=persist)
    capture.push_frame = AsyncMock()
    caller_frame = TranscriptionFrame(text="Hello", user_id="call-checkpoint", timestamp="now", finalized=True)
    await capture.process_frame(caller_frame, FrameDirection.DOWNSTREAM)
    await capture.process_frame(TTSSpeakFrame("How can I help?"), FrameDirection.DOWNSTREAM)

    assert [item["ordinal"] for item in capture.segments] == [0, 1]
    assert capture.segments[0]["started_at_ms"] < capture.segments[1]["started_at_ms"]
    assert persist.await_args_list[0].args == ([capture.segments[0]],)
    assert persist.await_args_list[1].args == ([capture.segments[1]],)
    assert capture.push_frame.await_args_list[0].args[0] is caller_frame
    assert capture.push_frame.await_count == 2


@pytest.mark.asyncio
async def test_terminal_status_callback_flushes_active_capture_without_stopping_stream(monkeypatch):
    call_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        status=CallStatus.COMPLETED.value,
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    from app.services import call_service
    monkeypatch.setattr(call_service, "reconcile_terminal_call_state", AsyncMock())
    persist = AsyncMock()
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(plivo_routes, "_persist_plivo_stream_transcript", persist)
    monkeypatch.setattr(plivo_routes, "_enqueue_plivo_post_call_if_ready", enqueue)
    active_turns = [{"speaker": "customer", "text": "Hi", "ordinal": 0}]
    plivo_routes._ACTIVE_PLIVO_TRANSCRIPT_CAPTURES[str(call_id)] = active_turns
    body = b"CallStatus=completed&Duration=12"
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    path = f"/api/v1/plivo/status/{call_id}"
    request = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "path": path,
        "raw_path": path.encode(), "query_string": b"", "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https", "server": ("voice.example.test", 443), "client": ("127.0.0.1", 12345), "root_path": "",
    }, receive)

    try:
        assert await plivo_routes.plivo_status_callback(str(call_id), request, db) == {"ok": True}
    finally:
        plivo_routes._ACTIVE_PLIVO_TRANSCRIPT_CAPTURES.pop(str(call_id), None)

    persist.assert_awaited_once_with(str(call_id), list(active_turns))
    enqueue.assert_awaited_once_with(call_id)


@pytest.mark.asyncio
async def test_stream_transcript_checkpoint_upserts_call_rows_idempotently(monkeypatch):
    from app.models.call import Call, CallEvent, Transcript, TranscriptSegment

    call_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    call = SimpleNamespace(
        id=call_id, tenant_id=tenant_id, telephony_provider="plivo", transcript_id=None,
    )
    store = {"event": None, "transcript": None, "segments": {}}

    class Result:
        def __init__(self, value):
            self.value = value
        def scalar_one_or_none(self):
            return self.value
        def scalars(self):
            return self
        def first(self):
            return self.value

    class FakeDB:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            return False
        async def execute(self, query):
            entity = query.column_descriptions[0]["entity"]
            if entity is Call:
                return Result(call)
            if entity is CallEvent:
                return Result(store["event"])
            if entity is Transcript:
                return Result(store["transcript"])
            raise AssertionError(f"Unexpected entity: {entity}")
        async def get(self, model, key):
            if model is Transcript:
                return store["transcript"] if call.transcript_id == key else None
            if model is TranscriptSegment:
                return store["segments"].get(key)
            return None
        def add(self, item):
            if isinstance(item, CallEvent):
                store["event"] = item
            elif isinstance(item, Transcript):
                store["transcript"] = item
            elif isinstance(item, TranscriptSegment):
                store["segments"][item.id] = item
        async def flush(self):
            if store["transcript"] is not None and store["transcript"].id is None:
                store["transcript"].id = uuid.uuid4()
        async def commit(self):
            pass

    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", FakeDB)
    turns = [
        {"speaker": "customer", "text": "Namaste", "ordinal": 0, "started_at_ms": 10},
        {"speaker": "ai", "text": "Hello", "ordinal": 1, "started_at_ms": 20},
    ]
    await plivo_routes._persist_plivo_stream_transcript(str(call_id), turns)
    await plivo_routes._persist_plivo_stream_transcript(str(call_id), turns)

    assert call.transcript_id == store["transcript"].id
    assert store["transcript"].full_text == "Namaste\nHello"
    assert len(store["segments"]) == 2
    assert [item["ordinal"] for item in json.loads(store["event"].payload_json)] == [0, 1]


@pytest.mark.asyncio
async def test_answer_endpoint_returns_stream_xml_only_when_flagged(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=CallStatus.IN_PROGRESS.value,
    )
    db_result = MagicMock()
    db_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=db_result)
    class MappingState:
        async def bind_provider_call(self, **_mapping):
            return True

    monkeypatch.setattr(plivo_routes, "get_plivo_stream_state", lambda: MappingState())
    body = b"CallUUID=provider-call-uuid&RequestUUID=request-uuid"

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    path = f"/api/v1/plivo/xml/{call_id}"
    request = Request({
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"sig=synthetic",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https",
        "server": ("voice.example.test", 443),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }, receive)

    response = await plivo_routes.plivo_answer_xml(str(call_id), request, db)
    from xml.etree import ElementTree

    stream = ElementTree.fromstring(response.body).find("Stream")
    assert response.status_code == 200
    assert stream is not None
    assert stream.attrib["bidirectional"] == "true"
    assert stream.attrib["keepCallAlive"] == "true"
    assert str(call_id) in stream.text


@pytest.mark.asyncio
async def test_answer_endpoint_fails_closed_when_streaming_disabled(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", False)
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=CallStatus.IN_PROGRESS.value,
    )
    db_result = MagicMock()
    db_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=db_result)
    path = f"/api/v1/plivo/xml/{call_id}"

    async def receive():
        return {"type": "http.request", "body": b"CallUUID=provider-call&RequestUUID=request-uuid", "more_body": False}

    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"sig=synthetic",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "scheme": "https",
            "server": ("voice.example.test", 443),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
        },
        receive,
    )

    with pytest.raises(HTTPException) as error:
        await plivo_routes.plivo_answer_xml(str(call_id), request, db)

    assert error.value.status_code == 503
    assert "no legacy fallback" in error.value.detail


@pytest.mark.asyncio
async def test_answer_callback_binds_calluuid_to_persisted_request_uuid(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=CallStatus.IN_PROGRESS.value,
    )
    db_result = MagicMock()
    db_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=db_result)

    class MappingState:
        mapping = None

        async def bind_provider_call(self, **mapping):
            self.mapping = mapping
            return True

    state = MappingState()
    monkeypatch.setattr(plivo_routes, "get_plivo_stream_state", lambda: state)
    body = b"CallUUID=provider-call-uuid&RequestUUID=request-uuid"
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    path = f"/api/v1/plivo/xml/{call_id}"
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "server": ("voice.example.test", 443),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
        },
        receive,
    )

    response = await plivo_routes.plivo_answer_xml(str(call_id), request, db)

    assert response.status_code == 200
    assert state.mapping == {
        "provider_call_id": "provider-call-uuid",
        "request_uuid": "request-uuid",
        "call_id": str(call_id),
    }


def test_websocket_sdk_known_answer_vectors_accept_wss_and_https():
    token = "test-auth-token-0123456789abcdef"
    nonce = "05429567804466091622"
    path_query = (
        "/api/v1/plivo/stream/29dc5a58-54bb-4216-92e0-bda398800e76"
        "?sig=0123456789abcdef0123456789abcdef01234567"
    )
    host = "washtub-enigmatic-stadium.ngrok-free.dev"
    vectors = {
        "wss": f"wss://{host}{path_query}",
        "https": f"https://{host}{path_query}",
    }
    signatures = {
        "wss": "vAXhdKXGRNr7/OeuMuOz363YWAoRnM6Db1EB5LzpI0c=",
        "https": "wdC4bO9reOwsitwf10cEM3P/bzDgJYtqBfmNMsxW7SA=",
    }

    for scheme, url in vectors.items():
        headers = {
            "X-Plivo-Signature-V3": signatures[scheme],
            "X-Plivo-Signature-V3-Nonce": nonce,
        }
        assert verify_plivo_websocket_signature(token, url, headers)
        # Ma-V3 uses the configured main token; this vector uses the same test token.
        assert verify_plivo_websocket_signature(
            token,
            url,
            {
                "X-Plivo-Signature-Ma-V3": signatures[scheme],
                "X-Plivo-Signature-V3-Nonce": nonce,
            },
            main_account_auth_token=token,
        )


def test_websocket_sdk_format_rejects_legacy_and_tampered_inputs():
    token = "test-auth-token-0123456789abcdef"
    nonce = "05429567804466091622"
    url = (
        "https://washtub-enigmatic-stadium.ngrok-free.dev"
        "/api/v1/plivo/stream/29dc5a58-54bb-4216-92e0-bda398800e76"
        "?sig=0123456789abcdef0123456789abcdef01234567"
    )
    valid = "wdC4bO9reOwsitwf10cEM3P/bzDgJYtqBfmNMsxW7SA="
    headers = {
        "X-Plivo-Signature-V3": valid,
        "X-Plivo-Signature-V3-Nonce": nonce,
    }
    assert not verify_plivo_websocket_signature(token, url, headers, method="POST")
    assert not verify_plivo_websocket_signature(
        token, url, {**headers, "X-Plivo-Signature-V3": "S/cqgo7LTd38mzE2dm4mu2XMBpO2Y15r27B3pRx2K2k="}
    )
    assert not verify_plivo_websocket_signature(
        token, url.replace("/stream/29dc5a58", "/stream/tampered"), headers
    )
    assert not verify_plivo_websocket_signature(
        token, url.replace("sig=0123456789abcdef", "sig=ffffffffffffffff"), headers
    )
    assert not verify_plivo_websocket_signature(
        token, url, {**headers, "X-Plivo-Signature-V3-Nonce": "wrong-nonce"}
    )
    assert not verify_plivo_websocket_signature("wrong-test-token", url, headers)
    assert verify_plivo_websocket_signature(
        token,
        url,
        {**headers, "X-Plivo-Signature-V3": f"invalid, {valid}"},
    )
    assert not verify_plivo_websocket_signature(
        token, url, {"X-Plivo-Signature-V3": valid}
    )
    assert not verify_plivo_websocket_signature(token, url, {})


def test_websocket_signature_query_normalization_matches_sdk_semantics():
    token = "test-auth-token-0123456789abcdef"
    nonce = "05429567804466091622"
    url = (
        "https://washtub-enigmatic-stadium.ngrok-free.dev"
        "/api/v1/plivo/stream/29dc5a58-54bb-4216-92e0-bda398800e76"
        "?z=last&sig=0123456789abcdef0123456789abcdef01234567&a=hello%20world"
    )
    # SDK normalization sorts query keys and decodes query values before signing.
    canonical = (
        "https://washtub-enigmatic-stadium.ngrok-free.dev"
        "/api/v1/plivo/stream/29dc5a58-54bb-4216-92e0-bda398800e76"
        "?a=hello world&sig=0123456789abcdef0123456789abcdef01234567&z=last"
    )
    signature = "J4cB7/qc2cbrnKrv9eIWMlqhY8QhyEdJL8aePU0+IQ4="
    assert verify_plivo_websocket_signature(
        token,
        url,
        {"X-Plivo-Signature-V3": signature, "X-Plivo-Signature-V3-Nonce": nonce},
    )


def test_websocket_signature_debug_diagnostics_redact_sensitive_values(monkeypatch):
    token = "synthetic-secret-token"
    nonce = "synthetic-secret-nonce"
    query_value = "synthetic-query-secret%2Fvalue"
    url = f"https://voice.example.test/api/v1/plivo/stream/id?sig={query_value}"
    monkeypatch.setattr(settings, "DEBUG", True)
    debug_log = MagicMock()
    monkeypatch.setattr(signing_module.logger, "debug", debug_log)

    assert not verify_plivo_websocket_signature(
        token,
        url,
        {
            "X-Plivo-Signature-V3": "synthetic-invalid-signature",
            "X-Plivo-Signature-V3-Nonce": nonce,
        },
    )
    entries = [call for call in debug_log.call_args_list if call.args]
    candidate_entry = next(
        call for call in entries
        if call.args[0] == "plivo_websocket_signature_candidate_diagnostic"
    )
    rendered = repr(candidate_entry.kwargs)
    for secret in (token, nonce, query_value, "synthetic-invalid-signature"):
        assert secret not in rendered
    assert "https_received_withquery" in rendered
    assert "wss_received_withquery" in rendered


def test_debug_token_sanity_diagnostic_never_logs_token_content(monkeypatch):
    associated_token = " \r\n'associated-secret-token'\t"
    main_token = "main-secret-token"
    monkeypatch.setattr(settings, "DEBUG", True)
    debug_log = MagicMock()
    monkeypatch.setattr(signing_module.logger, "debug", debug_log)

    assert not verify_plivo_websocket_signature(
        associated_token,
        "https://voice.example.test/api/v1/plivo/stream/id",
        {
            "X-Plivo-Signature-V3": "synthetic-invalid-signature",
            "X-Plivo-Signature-V3-Nonce": "synthetic-private-nonce",
        },
        main_account_auth_token=main_token,
    )
    sanity_entry = next(
        call for call in debug_log.call_args_list
        if call.args and call.args[0] == "plivo_websocket_auth_token_sanity"
    )
    fields = sanity_entry.kwargs
    assert fields["associated"]["length"] == len(associated_token)
    assert fields["associated"]["has_leading_or_trailing_whitespace"] is True
    assert fields["associated"]["has_surrounding_quotes"] is True
    assert fields["associated"]["contains_CR_or_LF"] is True
    assert fields["main"]["configured"] is True
    assert fields["associated_equals_main"] is False
    rendered = repr(fields)
    for secret in (
        associated_token,
        main_token,
        "associated-secret-token",
        "synthetic-private-nonce",
        "synthetic-invalid-signature",
    ):
        assert secret not in rendered


def test_debug_signature_candidate_grid_reports_only_matching_axes(monkeypatch):
    configured_token = " 'token-for-diagnostic' "
    whitespace_stripped_token = "'token-for-diagnostic'"
    quote_stripped_token = "token-for-diagnostic"
    nonce = "synthetic-private-nonce"
    query_value = "synthetic-query-private-value"
    candidate_url = (
        "http://voice.example.test:443/api/v1/plivo/stream/id"
        f"?sig={query_value}"
    )
    canonical = f"{candidate_url}.{nonce}"
    signatures = [
        base64.b64encode(
            hmac.new(candidate_token.encode(), canonical.encode(), hashlib.sha256).digest()
        ).decode("ascii")
        for candidate_token in (whitespace_stripped_token, quote_stripped_token)
    ]
    signature = ",".join(signatures)
    monkeypatch.setattr(settings, "DEBUG", True)
    debug_log = MagicMock()
    monkeypatch.setattr(signing_module.logger, "debug", debug_log)

    signing_module.diagnose_plivo_websocket_signature_forms(
        configured_token,
        "https://voice.example.test/api/v1/plivo/stream/id?sig=" + query_value,
        {
            "X-Plivo-Signature-V3": signature,
            "X-Plivo-Signature-V3-Nonce": nonce,
        },
        nonce,
    )

    candidate_entry = next(
        call for call in debug_log.call_args_list
        if call.args and call.args[0] == "plivo_websocket_signature_candidate_diagnostic"
    )
    matches = candidate_entry.kwargs["candidate_matches"]["v3"]
    assert len(matches["raw"]) == 16
    assert all(
        isinstance(matched, bool)
        for variant_matches in matches.values()
        for matched in variant_matches.values()
    )
    assert matches["raw"]["http_explicit443_withquery"] is False
    assert matches["whitespace_stripped"]["http_explicit443_withquery"] is True
    assert matches["quote_stripped"]["http_explicit443_withquery"] is True
    assert candidate_entry.kwargs["matched_axes"] == [
        {
            "signature_version": "v3",
            "token_source": "associated",
            "token_variant": "whitespace_stripped",
            "scheme": "http",
            "port": "explicit443",
            "query": "withquery",
        },
        {
            "signature_version": "v3",
            "token_source": "associated",
            "token_variant": "quote_stripped",
            "scheme": "http",
            "port": "explicit443",
            "query": "withquery",
        },
    ]
    rendered = repr(candidate_entry.kwargs)
    for secret in (
        configured_token,
        whitespace_stripped_token,
        quote_stripped_token,
        nonce,
        query_value,
        signature,
    ):
        assert secret not in rendered


def test_websocket_signature_url_uses_public_https_upgrade_uri_and_raw_target(monkeypatch):
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test:8443")
    websocket = SimpleNamespace(
        scope={
            "raw_path": b"/api/v1/plivo/stream/call%2Did",
            "query_string": b"sig=raw%2Fvalue&x=1",
        },
        url=SimpleNamespace(path="/decoded-fallback"),
    )
    assert plivo_routes._plivo_websocket_signature_url(websocket) == (
        "https://voice.example.test:8443/api/v1/plivo/stream/call%2Did?sig=raw%2Fvalue&x=1"
    )

def _answer_callback_request(call_id):
    body = b"CallUUID=provider-call-uuid&RequestUUID=request-uuid"
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    path = f"/api/v1/plivo/xml/{call_id}"
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"sig=synthetic",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "scheme": "https",
            "server": ("voice.example.test", 443),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
        },
        receive,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [CallStatus.COMPLETED.value, CallStatus.FAILED.value, CallStatus.CANCELED.value],
)
async def test_terminal_answer_callback_does_not_bind_provider_identity(monkeypatch, status):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_request", AsyncMock(return_value=True))
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=status,
    )
    db_result = MagicMock()
    db_result.scalar_one_or_none.return_value = call
    db = MagicMock()
    db.execute = AsyncMock(return_value=db_result)

    class MappingState:
        bind_calls = 0

        async def bind_provider_call(self, **_mapping):
            self.bind_calls += 1
            return True

    state = MappingState()
    monkeypatch.setattr(plivo_routes, "get_plivo_stream_state", lambda: state)

    with pytest.raises(HTTPException) as exc_info:
        await plivo_routes.plivo_answer_xml(
            str(call_id), _answer_callback_request(call_id), db
        )

    assert exc_info.value.status_code == 410
    assert state.bind_calls == 0


def test_start_event_correlates_call_and_stream_and_rejects_wrong_format():
    call_id = "provider-call-uuid"
    stream_id = "stream-uuid"
    event = {
        "event": "start",
        "start": {
            "callId": call_id,
            "streamId": stream_id,
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000},
        },
    }
    assert validate_start_event(event) == (call_id, stream_id)
    with pytest.raises(ValueError, match="authenticated call mapping"):
        validate_start_event(event, expected_provider_call_id="different-call")
    event["start"]["mediaFormat"]["sampleRate"] = 16000
    with pytest.raises(ValueError, match="8 kHz μ-law"):
        validate_start_event(event)


@pytest.mark.asyncio
async def test_plivo_serializer_handles_media_stop_playback_and_barge_in():
    serializer = VoxAIPlivoFrameSerializer(
        stream_id="stream-1",
        call_id="provider-call-1",
        params=PlivoFrameSerializer.InputParams(
            plivo_sample_rate=8000,
            sample_rate=16000,
            auto_hang_up=False,
        ),
    )
    await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000))

    media = {
        "event": "media",
        "streamId": "stream-1",
        "media": {"track": "inbound", "payload": base64.b64encode(b"\x00" * 1600).decode()},
    }
    inbound = await serializer.deserialize(json.dumps(media))
    assert isinstance(inbound, InputAudioRawFrame)
    assert inbound.sample_rate == 16000
    assert inbound.num_channels == 1
    assert inbound.audio

    outbound = await serializer.serialize(
        TTSAudioRawFrame(audio=struct.pack("<3200h", *([0] * 3200)), sample_rate=16000, num_channels=1)
    )
    play_audio = json.loads(outbound)
    assert play_audio["event"] == "playAudio"
    assert play_audio["media"]["contentType"] == "audio/x-mulaw"
    assert play_audio["media"]["sampleRate"] == 8000
    assert base64.b64decode(play_audio["media"]["payload"])

    clear_audio = json.loads(await serializer.serialize(InterruptionFrame()))
    assert clear_audio == {"event": "clearAudio", "streamId": "stream-1"}
    assert isinstance(
        await serializer.deserialize(json.dumps({"event": "stop", "streamId": "stream-1"})), EndFrame
    )
    assert await serializer.deserialize(json.dumps({"event": "stop", "streamId": "stale-stream"})) is None
    assert await serializer.deserialize(json.dumps({**media, "streamId": "stale-stream"})) is None
    mismatched_start = {
        "event": "start",
        "start": {"callId": "other-call", "streamId": "other-stream"},
    }
    assert await serializer.deserialize(json.dumps(mismatched_start)) is None
    duplicate_start = {
        "event": "start",
        "start": {"callId": "provider-call-1", "streamId": "stream-1"},
    }
    assert isinstance(await serializer.deserialize(json.dumps(duplicate_start)), EndFrame)


@pytest.mark.asyncio
async def test_mock_stt_preserves_first_voice_frame_and_mock_llm_emits_tts_frame():
    stt = MockSTTProcessor(call_id="internal-call-id", silence_frames=2, rms_threshold=450)
    stt.push_frame = AsyncMock()
    llm = MockLLMProcessor(call_id="internal-call-id")
    llm.push_frame = AsyncMock()

    first_pcm = struct.pack("<320h", *([1200] * 320))
    quiet_preroll = InputAudioRawFrame(
        struct.pack("<320h", *([100] * 320)), sample_rate=16000, num_channels=1
    )
    voice_frame = InputAudioRawFrame(first_pcm, sample_rate=16000, num_channels=1)
    silence_frame = InputAudioRawFrame(bytes(640), sample_rate=16000, num_channels=1)
    await stt.process_frame(quiet_preroll, FrameDirection.DOWNSTREAM)
    await stt.process_frame(voice_frame, FrameDirection.DOWNSTREAM)
    await stt.process_frame(silence_frame, FrameDirection.DOWNSTREAM)
    await stt.process_frame(silence_frame, FrameDirection.DOWNSTREAM)

    pushed = [call.args[0] for call in stt.push_frame.await_args_list]
    assert any(isinstance(frame, InterruptionFrame) for frame in pushed)
    transcription = next(frame for frame in pushed if isinstance(frame, TranscriptionFrame))
    assert "2560 bytes" in transcription.text
    await llm.process_frame(transcription, FrameDirection.DOWNSTREAM)
    response_frame = llm.push_frame.await_args.args[0]
    assert isinstance(response_frame, TTSSpeakFrame)
    assert "protocol validation" in response_frame.text


class FakePiperVoice:
    def __init__(self, sample_rate=16000, payload=b"\x01\x00" * 1600):
        self.config = SimpleNamespace(sample_rate=sample_rate)
        self.payload = payload
        self.synthesized = []

    def synthesize(self, text):
        self.synthesized.append(text)
        yield SimpleNamespace(audio_int16_bytes=self.payload)


@pytest.mark.asyncio
async def test_piper_pipecat_adapter_streams_voice_chunks_and_uses_configured_voice():
    voices = {"hi": FakePiperVoice(), "en": FakePiperVoice()}
    service = PiperPipecatTTSService(voices, call_id="internal-call-id", language="hi")
    service._settings.validate_complete()
    assert service._settings.model is None
    assert service._settings.voice == settings.PIPER_HINDI_VOICE
    assert service._settings.language == "hi"

    frames = [frame async for frame in service.run_tts("नमस्ते", "context-1")]
    assert frames and all(isinstance(frame, TTSAudioRawFrame) for frame in frames)
    assert b"".join(frame.audio for frame in frames) == voices["hi"].payload
    assert frames[0].sample_rate == 16000 and frames[0].num_channels == 1
    assert voices["hi"].synthesized == ["नमस्ते"]
    assert voices["en"].synthesized == []


@pytest.mark.asyncio
async def test_piper_cancelled_synthesis_does_not_poison_the_next_turn():
    class InterruptedVoice(FakePiperVoice):
        def synthesize(self, text):
            self.synthesized.append(text)
            raise asyncio.CancelledError()
            yield  # Keep this a synchronous iterator, like Piper's API.

    voices = {"hi": InterruptedVoice(), "en": FakePiperVoice()}
    service = PiperPipecatTTSService(voices, call_id="barge-in", language="hi")

    async def collect():
        return [frame async for frame in service.run_tts("Namaste", "interrupted-context")]

    with pytest.raises(asyncio.CancelledError):
        await collect()

    voices["hi"] = FakePiperVoice()
    frames = [frame async for frame in service.run_tts("Namaste, aap kaise hain?", "next-context")]
    assert frames and all(isinstance(frame, TTSAudioRawFrame) for frame in frames)
    assert b"".join(frame.audio for frame in frames) == voices["hi"].payload


@pytest.mark.asyncio
async def test_piper_discards_incomplete_pcm16_sample_before_streaming():
    voices = {
        "hi": FakePiperVoice(payload=b"\x01\x00" * 160 + b"\xff"),
        "en": FakePiperVoice(),
    }
    service = PiperPipecatTTSService(voices, call_id="aligned-audio", language="hi")

    frames = [frame async for frame in service.run_tts("Namaste", "aligned-context")]

    assert frames and all(isinstance(frame, TTSAudioRawFrame) for frame in frames)
    assert all(frame.audio and len(frame.audio) % 2 == 0 for frame in frames)


@pytest.mark.asyncio
async def test_piper_greeting_warmup_caches_resampled_audio_after_plivo_serialization():
    from app.voice_pipeline import plivo_stream

    plivo_stream._GREETING_AUDIO_CACHE.clear()
    voices = {
        "hi": FakePiperVoice(sample_rate=22050, payload=b"\x01\x00" * 22050),
        "en": FakePiperVoice(sample_rate=22050, payload=b"\x02\x00" * 22050),
    }
    proper_names = ("Aria", "Northstar Example")
    metrics = await plivo_stream.warmup_plivo_greetings(
        voices,
        proper_names=proper_names,
        agent_name="Aria",
        company_name="Northstar Example",
        spoken_company_name="Northstar Example",
        gender="female",
    )
    greeting = plivo_stream.greeting_for_language(
        "hi", agent_name="Aria", company_name="Northstar Example",
        spoken_company_name="Northstar Example", gender="female",
    )
    cached = plivo_stream.get_cached_greeting_audio(
        text=greeting, voice=settings.PIPER_HINDI_VOICE, language="hi"
    )
    assert cached and len(cached) > 0
    assert len(cached) == 16000 * 2  # 1 second at the Pipecat 16 kHz PCM rate.
    assert metrics["hi"]["audio_bytes"] == len(cached)
    assert metrics["hi"]["synthesis_ms"] >= 0
    assert metrics["hi"]["serialization_ms"] >= 0
    assert voices["hi"].synthesized == [
        plivo_stream.normalize_piper_speech_text(
            greeting, "hi", proper_names=proper_names, phonetic_english=True
        )
    ]
    english_greeting = plivo_stream.greeting_for_language(
        "en", agent_name="Aria", company_name="Northstar Example",
        spoken_company_name="Northstar Example", gender="female",
    )
    assert voices["en"].synthesized == [
        plivo_stream.normalize_piper_speech_text(english_greeting, "en", proper_names=proper_names)
    ]


def test_hindi_piper_phonetic_mode_transliterates_general_english_terms_and_dynamic_identity():
    speech = normalize_piper_speech_text(
        "Website platform services are available.",
        "hi",
        proper_names=("Aarav Example",),
        phonetic_english=True,
    )
    assert "वेबसाइट" in speech
    assert "प्लेटफ़ॉर्म" in speech
    assert "सर्विसेज़" in speech
    assert "Aarav Example" not in speech
    assert all(not token.isascii() for token in speech.split())


@pytest.mark.asyncio
async def test_piper_pipecat_adapter_uses_cached_greeting_and_defers_noise_interruption():
    from unittest.mock import AsyncMock
    from app.voice_pipeline import plivo_stream

    voices = {"hi": FakePiperVoice(), "en": FakePiperVoice()}
    service = PiperPipecatTTSService(voices, call_id="cached-call", language="hi")
    service.push_frame = AsyncMock()
    greeting = greeting_for_language("hi")
    cached = b"\x02\x00" * 640
    plivo_stream._GREETING_AUDIO_CACHE[(greeting, settings.PIPER_HINDI_VOICE, "hi", 16000)] = cached

    service.protect_initial_greeting(1.0)
    await service.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
    assert service.push_frame.await_count == 0

    frames = [frame async for frame in service.run_tts(greeting, "cached-context")]
    assert len(frames) == 2
    assert all(isinstance(frame, TTSAudioRawFrame) for frame in frames)
    assert b"".join(frame.audio for frame in frames) == cached
    assert not voices["hi"].synthesized


@pytest.mark.asyncio
async def test_greeting_interruption_is_forwarded_after_protection_expires(monkeypatch):
    service = PiperPipecatTTSService(
        {"hi": FakePiperVoice(), "en": FakePiperVoice()}, call_id="after-greeting"
    )
    forwarded = []

    async def record_base_process_frame(instance, frame, direction):
        forwarded.append((instance, frame, direction))

    monkeypatch.setattr(
        "app.voice_pipeline.plivo_stream.TTSService.process_frame",
        record_base_process_frame,
    )
    service.protect_initial_greeting(0)
    interruption = InterruptionFrame()
    await service.process_frame(interruption, FrameDirection.DOWNSTREAM)
    assert forwarded == [(service, interruption, FrameDirection.DOWNSTREAM)]


def test_hosted_inference_defaults_off_and_mock_modes_are_protocol_only():
    from app.core.config import Settings

    defaults = Settings(_env_file=None)
    assert defaults.PLIVO_STREAM_USE_HOSTED_STT is False
    assert defaults.PLIVO_STREAM_USE_HOSTED_LLM is False
    assert defaults.PLIVO_STREAM_STT_MODE == "mock"
    assert defaults.PLIVO_STREAM_LLM_MODE == "mock"


class FakeRedis:
    """Minimal atomic Redis fake with controllable expiry for security tests."""

    def __init__(self):
        self.values = {}
        self.now = 0.0
        self.lock = asyncio.Lock()

    def _live_value(self, key):
        value = self.values.get(key)
        if value and value[1] is not None and value[1] <= self.now:
            self.values.pop(key, None)
            return None
        return value

    async def set(self, key, value, *, nx=False, ex=None, px=None):
        async with self.lock:
            if self._live_value(key) is not None and nx:
                return None
            ttl = (px / 1000) if px is not None else ex
            self.values[key] = (value, self.now + ttl if ttl is not None else None)
            return True

    async def get(self, key):
        async with self.lock:
            value = self._live_value(key)
            return value[0] if value else None

    async def mget(self, *keys):
        async with self.lock:
            return [
                value[0] if (value := self._live_value(key)) else None
                for key in keys
            ]

    async def eval(self, script, numkeys, key, *args):
        async with self.lock:
            if "by_call" in script:
                provider_key = args[0]
                by_call = self._live_value(key)
                by_provider = self._live_value(provider_key)
                if by_call and by_call[0] != args[1]:
                    return 0
                if by_provider and by_provider[0] != args[2]:
                    return 0
                expires_at = self.now + int(args[3])
                self.values.setdefault(key, (args[1], expires_at))
                self.values.setdefault(provider_key, (args[2], expires_at))
                return 1
            assert numkeys == 1
            value = self._live_value(key)
            if value is None or value[0] != args[0]:
                return 0
            if "EXPIRE" in script:
                self.values[key] = (value[0], self.now + int(args[1]))
            else:
                self.values.pop(key, None)
            return 1


@pytest.mark.asyncio
async def test_redis_nonce_replay_rejected_and_concurrent_consumption_is_atomic():
    redis = FakeRedis()
    state = PlivoStreamState(redis)
    assert await state.consume_nonce("nonce-once") is True
    assert await state.consume_nonce("nonce-once") is False
    nonce_key = next(key for key in redis.values if key.startswith("voxai:plivo_stream:nonce:"))
    assert redis.values[nonce_key][1] == PLIVO_NONCE_TTL_SECONDS

    concurrent = await asyncio.gather(
        *(state.consume_nonce("same-concurrent-nonce") for _ in range(20))
    )
    assert sum(concurrent) == 1

    expired_redis = FakeRedis()
    expired_state = PlivoStreamState(expired_redis)
    assert await expired_state.consume_nonce("nonce-expires") is True
    expired_redis.now += PLIVO_NONCE_TTL_SECONDS + 1
    assert await expired_state.consume_nonce("nonce-expires") is True


@pytest.mark.asyncio
async def test_provider_call_mapping_binds_calluuid_to_persisted_request_and_rejects_invalid_id():
    state = PlivoStreamState(FakeRedis())
    assert await state.bind_provider_call(
        provider_call_id="plivo-call-uuid", request_uuid="plivo-request-uuid", call_id="call-a"
    )
    assert await state.verify_provider_call(
        provider_call_id="plivo-call-uuid", request_uuid="plivo-request-uuid", call_id="call-a"
    )
    assert not await state.verify_provider_call(
        provider_call_id="forged-call-uuid", request_uuid="plivo-request-uuid", call_id="call-a"
    )
    assert not await state.bind_provider_call(
        provider_call_id="plivo-call-uuid", request_uuid="other-request", call_id="call-b"
    )


@pytest.mark.asyncio
async def test_stream_claim_is_atomic_per_call_independent_and_expires_safely():
    redis = FakeRedis()
    state = PlivoStreamState(redis)
    claims = await asyncio.gather(*(state.claim_call("call-a") for _ in range(12)))
    owners = [claim for claim in claims if claim is not None]
    assert len(owners) == 1
    claim = owners[0]
    independent_claim = await state.claim_call("call-b")
    assert independent_claim is not None
    assert await state.release_claim(independent_claim)
    assert await state.release_claim(
        type(claim)(call_id=claim.call_id, owner_token="different-owner")
    ) is False
    assert await state.claim_call("call-a") is None

    redis.now += STREAM_CLAIM_TTL_SECONDS + 1
    replacement = await state.claim_call("call-a")
    assert replacement is not None
    assert await state.release_claim(claim) is False
    assert await state.renew_claim(replacement) is True
    assert await state.release_claim(replacement) is True

    assert CALL_MAPPING_TTL_SECONDS == 24 * 60 * 60


@pytest.mark.asyncio
async def test_stream_cleanup_cancels_runner_and_releases_claim_even_if_worker_cancel_raises():
    call_id = "cleanup-call"
    redis = FakeRedis()
    state = PlivoStreamState(redis)
    claim = await state.claim_call(call_id)
    assert claim is not None
    runner_stopped = asyncio.Event()

    async def runner():
        try:
            await asyncio.Event().wait()
        finally:
            runner_stopped.set()

    runner_task = asyncio.create_task(runner())
    await asyncio.sleep(0)

    class FailingWorker:
        async def cancel(self, *, reason):
            raise RuntimeError("synthetic worker cancellation failure")

    await plivo_routes._cleanup_plivo_stream(
        worker=FailingWorker(),
        runner_task=runner_task,
        lease_task=None,
        lease_stop=None,
        state=state,
        claim=claim,
        call_id=call_id,
    )
    assert runner_task.done()
    assert runner_stopped.is_set()
    replacement = await state.claim_call(call_id)
    assert replacement is not None
    assert await state.release_claim(replacement)


def test_signed_fastapi_websocket_stream_accepts_generated_url_and_handles_stop(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(settings, "PIPER_DEFAULT_LANG", "en")
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_MODE", "adapter")
    monkeypatch.setattr(settings, "PLIVO_STREAM_STT_ADAPTER", "test:stt")
    monkeypatch.setattr(settings, "PLIVO_STREAM_LLM_ADAPTER", "test:llm")
    monkeypatch.setattr(settings, "JWT_SECRET", "synthetic-test-only-secret")
    monkeypatch.setattr(settings, "PLIVO_AUTH_TOKEN", "synthetic-plivo-test-token")
    monkeypatch.setattr(settings, "PLIVO_MAIN_AUTH_TOKEN", "")
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: True)

    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=CallStatus.IN_PROGRESS.value,
    )

    class FakeState:
        def __init__(self):
            self.released = []

        async def consume_nonce(self, nonce):
            return nonce == "nonce-1"

        async def verify_provider_call(self, *, provider_call_id, request_uuid, call_id):
            return (
                provider_call_id == "provider-call-id"
                and request_uuid == "request-uuid"
                and call_id == str(call_id_value)
            )

        async def claim_call(self, requested_call_id):
            from app.voice_pipeline.plivo_stream_security import StreamClaim

            return StreamClaim(requested_call_id, "test-owner")

        async def renew_claim(self, _claim):
            return True

        async def release_claim(self, claim):
            self.released.append(claim.call_id)
            return True

    call_id_value = call_id
    stream_state = FakeState()
    monkeypatch.setattr(
        plivo_routes, "get_plivo_stream_state", lambda: stream_state, raising=False
    )

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            result = MagicMock()
            result.scalar_one_or_none.return_value = call
            return result

    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", FakeDB)

    FakeDB.commit = AsyncMock()  # verified stream transition is durably committed
    fake_voices = {
        "hi": FakePiperVoice(payload=struct.pack("<3200h", *([120] * 3200))),
        "en": FakePiperVoice(payload=struct.pack("<3200h", *([120] * 3200))),
    }
    import app.voice_pipeline.plivo_stream as stream_module
    stream_module._GREETING_AUDIO_CACHE.clear()
    asyncio.run(stream_module.warmup_plivo_greetings(fake_voices))

    monkeypatch.setattr(stream_module, "validate_stream_adapter_configuration", lambda: None)
    observed = {"stt_audio": [], "llm_text": []}

    class ConfiguredSTTProcessor(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, InputAudioRawFrame):
                observed["stt_audio"].append(frame.audio)
                await self.push_frame(
                    TranscriptionFrame(
                        text="Caller asks for a demo",
                        user_id=str(call_id),
                        timestamp="now",
                        finalized=True,
                    ),
                    direction,
                )
                return
            await self.push_frame(frame, direction)

    class ConfiguredLLMProcessor(FrameProcessor):
        def configure_grounding_provider(self, _provider, **_kwargs):
            self.grounding_provider_configured = True

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, TranscriptionFrame):
                observed["llm_text"].append(frame.text)
                await self.push_frame(TTSSpeakFrame("I can help arrange a demo."), direction)
                return
            await self.push_frame(frame, direction)

    def make_configured_processor(_path, *, call_id, stage):
        if stage == "STT":
            return ConfiguredSTTProcessor(name=f"test-stt-{call_id}")
        return ConfiguredLLMProcessor(name=f"test-llm-{call_id}")

    monkeypatch.setattr(
        stream_module,
        "_configured_processor",
        make_configured_processor,
    )

    app = FastAPI()
    app.state.piper_ready = True
    app.state.piper_voices = fake_voices
    app.include_router(plivo_routes.router, prefix="/api/v1")
    stream_path = plivo_routes.build_plivo_stream_websocket_url(call_id)
    from urllib.parse import urlsplit

    parsed = urlsplit(stream_path)
    nonce = "nonce-1"
    canonical_url = f"https://voice.example.test{parsed.path}?{parsed.query}"
    provider_signature = "synthetic-provider-signature-for-mocked-route-verifier"
    start = {
        "event": "start",
        "start": {
            "callId": "provider-call-id",
            "streamId": "stream-id",
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000},
        },
    }
    with TestClient(app) as client:
        with client.websocket_connect(
            parsed.path + "?" + parsed.query,
            headers={
                "X-Plivo-Signature-V3": provider_signature,
                "X-Plivo-Signature-V3-Nonce": nonce,
            },
        ) as websocket:
            websocket.send_json(start)
            outgoing = websocket.receive_json()
            assert outgoing["event"] == "playAudio"
            assert outgoing["media"]["contentType"] == "audio/x-mulaw"
            assert outgoing["media"]["sampleRate"] == 8000
            websocket.send_json({
                "event": "media",
                "streamId": "stream-id",
                "media": {
                    "track": "inbound",
                    "payload": base64.b64encode(b"\x00" * 1600).decode(),
                },
            })
            response = websocket.receive_json()
            assert response["event"] == "playAudio"
            assert response["media"]["contentType"] == "audio/x-mulaw"
            assert response["media"]["sampleRate"] == 8000
            websocket.send_json({
                "event": "media",
                "streamId": "stream-id",
                "media": {
                    "track": "inbound",
                    "payload": base64.b64encode(b"\x00" * 1600).decode(),
                },
            })
            second_response = websocket.receive_json()
            assert second_response["event"] == "playAudio"
            assert second_response["media"]["sampleRate"] == 8000
            websocket.send_json({"event": "stop", "streamId": "stream-id"})
    assert fake_voices["en"].synthesized
    assert len(observed["stt_audio"]) == 2
    assert observed["llm_text"] == ["Caller asks for a demo", "Caller asks for a demo"]
    assert stream_state.released == [str(call_id)]


class FakeRouteStreamState:
    def __init__(self, call_id: str, *, mapping_valid: bool = True, claim_available: bool = True):
        self.call_id = call_id
        self.mapping_valid = mapping_valid
        self.claim_available = claim_available
        self.consumed_nonces = []
        self.claims = []
        self.released = []

    async def consume_nonce(self, nonce):
        self.consumed_nonces.append(nonce)
        return nonce == "nonce-route"

    async def verify_provider_call(self, *, provider_call_id, request_uuid, call_id):
        return (
            self.mapping_valid
            and provider_call_id == "provider-call-id"
            and request_uuid == "request-uuid"
            and call_id == self.call_id
        )

    async def claim_call(self, call_id):
        from app.voice_pipeline.plivo_stream_security import StreamClaim

        if not self.claim_available:
            return None
        claim = StreamClaim(call_id, "route-owner")
        self.claims.append(claim)
        return claim

    async def renew_claim(self, _claim):
        return True

    async def release_claim(self, claim):
        self.released.append(claim)
        return True


class FakeRouteDB:
    def __init__(self, call):
        self.call = call

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _query):
        result = MagicMock()
        result.scalar_one_or_none.return_value = self.call
        return result


def _fake_stream_websocket(call_id):
    websocket = MagicMock()
    websocket.query_params = {"sig": "synthetic-internal-signature"}
    websocket.headers = {"X-Plivo-Signature-V3-Nonce": "nonce-route"}
    websocket.scope = {"query_string": b"sig=synthetic-internal-signature"}
    websocket.url.path = f"/api/v1/plivo/stream/{call_id}"
    websocket.accept = AsyncMock()
    websocket.close = AsyncMock()
    websocket.receive_json = AsyncMock(
        return_value={
            "event": "start",
            "start": {
                "callId": "provider-call-id",
                "streamId": "stream-route",
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000},
            },
        }
    )
    return websocket


def _configure_stream_route(monkeypatch, call_id, state, *, status=CallStatus.IN_PROGRESS.value):
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT", False)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(settings, "PIPER_DEFAULT_LANG", "en")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: True)
    monkeypatch.setattr(plivo_routes, "get_plivo_stream_state", lambda: state)
    call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=status,
    )
    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", lambda: FakeRouteDB(call))
    return call


@pytest.mark.asyncio
async def test_development_stream_requires_valid_provider_signature(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setenv("SKIP_PLIVO_SIG_VERIFY", "1")
    provider_verifier = MagicMock(return_value=False)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", provider_verifier)
    websocket = _fake_stream_websocket(call_id)
    websocket.receive_json = AsyncMock(side_effect=WebSocketDisconnect(code=1000))

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    provider_verifier.assert_called_once()
    websocket.accept.assert_not_awaited()
    websocket.close.assert_awaited_with(code=1008, reason="Invalid Plivo signature")
    assert state.consumed_nonces == []
    assert "Authorization" not in websocket.headers


@pytest.mark.asyncio
async def test_development_stream_accepts_valid_internal_hmac_when_provider_headers_are_absent(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "APP_ENV", "")
    monkeypatch.setattr(settings, "JWT_SECRET", "synthetic-dev-stream-secret")
    monkeypatch.setattr(settings, "PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT", True)
    provider_verifier = MagicMock(return_value=False)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", provider_verifier)
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", verify_call_webhook_signature)
    websocket = _fake_stream_websocket(call_id)
    websocket.headers = {}
    internal_signature = call_webhook_signature(call_id)
    websocket.query_params = {"sig": internal_signature}
    websocket.scope["query_string"] = f"sig={internal_signature}".encode()
    websocket.receive_json = AsyncMock(side_effect=WebSocketDisconnect(code=1000))

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    provider_verifier.assert_called_once()
    websocket.accept.assert_awaited_once()
    websocket.close.assert_not_awaited()
    # No provider nonce exists in this explicitly opted-in local mode.
    assert state.consumed_nonces == []


@pytest.mark.asyncio
async def test_development_internal_hmac_mode_rejects_partial_provider_headers(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT", True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: False)
    websocket = _fake_stream_websocket(call_id)
    websocket.headers = {"X-Plivo-Signature-V3": "present-but-invalid"}

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    websocket.accept.assert_not_awaited()
    websocket.close.assert_awaited_with(code=1008, reason="Invalid Plivo signature")
    assert state.consumed_nonces == []


@pytest.mark.asyncio
async def test_development_internal_hmac_mode_is_never_enabled_in_staging_or_production(monkeypatch):
    for env, app_env in (("staging", ""), ("production", ""), ("development", "production")):
        call_id = uuid.uuid4()
        state = FakeRouteStreamState(str(call_id))
        _configure_stream_route(monkeypatch, call_id, state)
        monkeypatch.setattr(settings, "ENV", env)
        monkeypatch.setattr(settings, "APP_ENV", app_env)
        monkeypatch.setattr(settings, "PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT", True)
        monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: False)
        websocket = _fake_stream_websocket(call_id)
        websocket.headers = {}

        await plivo_routes.plivo_audio_stream(websocket, str(call_id))

        websocket.accept.assert_not_awaited()
        websocket.close.assert_awaited_with(code=1008, reason="Invalid Plivo signature")
        assert state.consumed_nonces == []


@pytest.mark.asyncio
async def test_stream_route_passes_unconfigured_main_token_as_missing(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "PLIVO_AUTH_TOKEN", "synthetic-account-token")
    monkeypatch.setattr(settings, "PLIVO_MAIN_AUTH_TOKEN", "")
    verifier = MagicMock(return_value=False)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", verifier)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert verifier.call_args.kwargs["main_account_auth_token"] is None
    websocket.close.assert_awaited_with(code=1008, reason="Invalid Plivo signature")


@pytest.mark.asyncio
async def test_development_stream_still_rejects_invalid_internal_hmac(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: False)
    provider_verifier = MagicMock(return_value=True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", provider_verifier)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    websocket.accept.assert_not_awaited()
    websocket.close.assert_awaited_with(code=1008, reason="Invalid stream authorization")
    provider_verifier.assert_not_called()
    assert state.consumed_nonces == []


@pytest.mark.asyncio
async def test_production_stream_rejects_invalid_provider_signature_before_accept(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "production")
    provider_verifier = MagicMock(return_value=False)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", provider_verifier)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    provider_verifier.assert_called_once()
    websocket.accept.assert_not_awaited()
    websocket.close.assert_awaited_with(code=1008, reason="Invalid Plivo signature")


@pytest.mark.asyncio
async def test_invalid_provider_signature_log_has_safe_candidate_context(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    monkeypatch.setattr(settings, "ENV", "production")
    monkeypatch.setattr(settings, "PLIVO_AUTH_TOKEN", "synthetic-associated-token")
    monkeypatch.setattr(settings, "PLIVO_MAIN_AUTH_TOKEN", "synthetic-main-token")
    websocket = _fake_stream_websocket(call_id)
    websocket.headers.update(
        {
            "X-Plivo-Signature-V3": "synthetic-v3-a, synthetic-v3-b",
            "X-Plivo-Signature-Ma-V3": "synthetic-ma-v3",
            "host": "voice.example.test",
            "x-forwarded-host": "voice.example.test",
            "x-forwarded-proto": "https",
        }
    )
    websocket.scope["query_string"] = (
        b"sig=synthetic-internal-signature&mode=duplex&api_key=synthetic-query-secret"
    )
    signature_logger = MagicMock()
    monkeypatch.setattr(plivo_routes.logger, "warning", signature_logger)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: False)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    event, fields = signature_logger.call_args.args[0], signature_logger.call_args.kwargs
    assert event == "plivo_stream_signature_invalid"
    assert fields["rejection_reason"] == "signature_mismatch"
    assert fields["signature_candidate_counts"] == {"v3": 2, "ma_v3": 1}
    assert fields["associated_auth_token_present"] is True
    assert fields["main_auth_token_present"] is True
    assert fields["main_token_uses_associated_token_fallback"] is False
    assert fields["nonce_present"] is True
    assert fields["has_query_string"] is True
    assert fields["has_sig_param"] is True
    assert fields["query_param_keys"] == ["api_key", "mode", "sig"]
    assert fields["reconstructed_scheme"] == "https"
    assert fields["reconstructed_host"] == "voice.example.test"
    assert fields["reconstructed_path"] == f"/api/v1/plivo/stream/{call_id}"
    assert fields["v3_header_present"] is True
    assert fields["ma_v3_header_present"] is True
    rendered = repr(fields)
    assert "synthetic-associated-token" not in rendered
    assert "synthetic-main-token" not in rendered
    assert "synthetic-v3-a" not in rendered
    assert "synthetic-ma-v3" not in rendered
    assert "synthetic-internal-signature" not in rendered
    assert "synthetic-query-secret" not in rendered
    assert "nonce-route" not in rendered


@pytest.mark.asyncio
async def test_invalid_provider_call_id_is_rejected_before_claim_or_pipeline(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id), mapping_valid=False)
    _configure_stream_route(monkeypatch, call_id, state)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert state.claims == []
    assert state.released == []
    websocket.close.assert_awaited_with(code=1008, reason="Provider call ID mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [CallStatus.COMPLETED.value, CallStatus.FAILED.value, CallStatus.CANCELED.value],
)
async def test_terminal_websocket_call_is_rejected_before_claim_or_pipeline(monkeypatch, status):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state, status=status)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert state.claims == []
    assert state.released == []
    websocket.close.assert_awaited_with(code=1008, reason="Call is no longer active")


@pytest.mark.asyncio
async def test_call_completed_between_initial_check_and_pipeline_start_releases_claim(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    active_call = _configure_stream_route(monkeypatch, call_id, state)
    completed_call = SimpleNamespace(
        id=call_id,
        telephony_provider="plivo",
        provider_call_id="request-uuid",
        status=CallStatus.COMPLETED.value,
    )
    reads = iter((active_call, completed_call))

    class StatusRaceDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            result = MagicMock()
            result.scalar_one_or_none.return_value = next(reads)
            return result

    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", StatusRaceDB)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert len(state.claims) == 1
    assert state.released == state.claims
    websocket.close.assert_awaited_with(code=1008, reason="Call is no longer active")


@pytest.mark.asyncio
async def test_replay_protection_store_failure_fails_closed_before_accept(monkeypatch):
    call_id = uuid.uuid4()
    monkeypatch.setattr(settings, "PLIVO_STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "BACKEND_URL", "https://voice.example.test")
    monkeypatch.setattr(plivo_routes, "verify_call_webhook_signature", lambda *_: True)
    monkeypatch.setattr(plivo_routes, "verify_plivo_websocket_signature", lambda *_, **__: True)

    class UnavailableState:
        async def consume_nonce(self, _nonce):
            raise ConnectionError("synthetic Redis outage")

    monkeypatch.setattr(plivo_routes, "get_plivo_stream_state", lambda: UnavailableState())
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    websocket.accept.assert_not_awaited()
    websocket.close.assert_awaited_with(code=1013, reason="Stream security is unavailable")


@pytest.mark.asyncio
async def test_duplicate_websocket_claim_is_rejected_without_starting_pipeline(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id), claim_available=False)
    _configure_stream_route(monkeypatch, call_id, state)
    websocket = _fake_stream_websocket(call_id)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert state.claims == []
    websocket.close.assert_awaited_with(
        code=1008, reason="A stream is already active for this call"
    )


@pytest.mark.asyncio
async def test_claim_is_released_when_pipeline_startup_fails(monkeypatch):
    call_id = uuid.uuid4()
    state = FakeRouteStreamState(str(call_id))
    _configure_stream_route(monkeypatch, call_id, state)
    websocket = _fake_stream_websocket(call_id)
    import app.voice_pipeline.plivo_stream as stream_module
    from app.services import call_service
    telephony_factory = MagicMock(side_effect=AssertionError("stream failure must not redial"))
    monkeypatch.setattr(call_service, "get_telephony_provider", telephony_factory)

    def fail_pipeline(*_args, **_kwargs):
        raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(stream_module, "build_plivo_pipeline", fail_pipeline)

    await plivo_routes.plivo_audio_stream(websocket, str(call_id))

    assert len(state.claims) == 1
    assert state.released == state.claims
    websocket.close.assert_awaited_with(code=1011, reason="Stream processing failed")
    telephony_factory.assert_not_called()
