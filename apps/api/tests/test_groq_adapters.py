import asyncio
import io
import json
import wave
from collections import UserDict
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    TTSStoppedFrame,
    TTSAudioRawFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.core.config import Settings, settings
from app.providers.voice.groq_adapters import (
    GroqStreamingLLMProcessor,
    GroqWhisperSTTProcessor,
)
from app.providers.voice import groq_adapters
from app.voice_pipeline.vad import VADEvent
from app.voice_pipeline.plivo_stream import PlivoAudioPlaybackStateProcessor
from app.voice_pipeline import vad as vad_module
from app.voice_pipeline.plivo_stream import PlivoHangupRequestedFrame
from app.voice_pipeline.plivo_stream import repair_mojibake_text


def test_grounding_accepts_faithful_paraphrase_but_rejects_added_claims():
    evidence = [{"content": "The premium plan costs seven hundred rupees and includes delivery."}]
    supported = "Premium pricing is seven hundred rupees, and delivery is included."
    unsupported = "Premium pricing is seven hundred rupees, and office support is available 24 hours."
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(supported, evidence, {})
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported(unsupported, evidence, {})


def test_grounding_accepts_concise_summary_but_rejects_an_unsupported_clause():
    evidence = [{"content": "The service helps small retailers organize inventory and review weekly sales trends."}]
    paraphrase = "It helps small retailers organize stock and review weekly sales."
    unsupported = "It helps small retailers organize stock, and it guarantees a 40 percent revenue increase."
    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(paraphrase, evidence, {})
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported(unsupported, evidence, {})


@pytest.mark.parametrize("question", [
    "kitna dena padega?",
    "Aur iske liye kitne paise lagenge?",
    "इसका कितना खर्च आएगा?",
    "How much would that set me back?",
    "What do you do for small businesses?",
])
def test_indirect_price_and_service_questions_require_knowledge(question):
    assert GroqStreamingLLMProcessor._requires_business_grounding(question)


@pytest.mark.asyncio
async def test_groq_transcription_context_repairs_mojibake_apostrophes():
    llm = GroqStreamingLLMProcessor(
        call_id="clean-utf8-context",
        client=SimpleNamespace(close=AsyncMock()),
    )
    llm._stream_response = AsyncMock()
    llm.push_frame = AsyncMock()

    await llm.process_frame(
        TranscriptionFrame(
            text="ІГÇÖm calling about VVnT SequorÇÖs service; नमस्ते।",
            user_id="clean-utf8-context", timestamp="now", finalized=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await llm._response_task

    assert llm._messages[-1]["content"] == "I’m calling about VVnT Sequor’s service; नमस्ते।"
    assert repair_mojibake_text("yourÇÖd") == "you’d"


def test_groq_llm_model_default_and_override(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    assert Settings(_env_file=None).GROQ_MODEL == "openai/gpt-oss-120b"
    assert Settings(_env_file=None, GROQ_MODEL="openai/gpt-oss-20b").GROQ_MODEL == "openai/gpt-oss-20b"
    assert Settings(_env_file=None, GROQ_API_KEYS=" key-a, key-b ").GROQ_API_KEYS == " key-a, key-b "
    assert Settings(_env_file=None, GROQ_FALLBACK_MODEL="openai/gpt-oss-20b").GROQ_FALLBACK_MODEL == "openai/gpt-oss-20b"


def test_groq_api_key_pool_trims_empty_entries_and_keeps_primary_first(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_API_KEY", " primary ")
    monkeypatch.setattr(groq_adapters.settings, "GROQ_API_KEYS", " , secondary, primary,  , tertiary ")

    assert groq_adapters._configured_groq_api_keys() == ["primary", "secondary", "tertiary"]


def test_groq_api_key_pool_uses_legacy_single_key_when_list_is_empty(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_API_KEY", " legacy ")
    monkeypatch.setattr(groq_adapters.settings, "GROQ_API_KEYS", " , , ")

    assert groq_adapters._configured_groq_api_keys() == ["legacy"]


def test_groq_token_budget_drops_old_turns_but_keeps_system_and_current_user():
    messages = [
        {"role": "system", "content": "Required grounding instructions."},
        {"role": "system", "content": "Retrieved tenant evidence."},
        {"role": "user", "content": "Old caller question " * 500},
        {"role": "assistant", "content": "Old answer " * 500},
        {"role": "user", "content": "Current question about the verified service."},
    ]
    trimmed = GroqStreamingLLMProcessor._budget_messages(messages, 1200)
    assert trimmed[:2] == messages[:2]
    assert trimmed[-1] == messages[-1]
    assert messages[2] not in trimmed


@pytest.mark.asyncio
async def test_groq_llm_processor_uses_configured_model(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_MODEL", "openai/gpt-oss-20b")
    client = SimpleNamespace(close=AsyncMock())

    processor = GroqStreamingLLMProcessor(call_id="call-1", client=client)
    try:
        assert processor.model == "openai/gpt-oss-20b"
    finally:
        await processor.cleanup()


@pytest.mark.asyncio
async def test_groq_429_uses_explicit_fallback_model_once_before_streaming(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_MODEL", "primary-model")
    monkeypatch.setattr(groq_adapters.settings, "GROQ_FALLBACK_MODEL", "fallback-model")
    limited = RuntimeError("rate limited")
    limited.status_code = 429

    class _ResponseStream:
        def __aiter__(self):
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content="Sure, we can continue.", tool_calls=None,
                ))])
            return chunks()

    create = AsyncMock(side_effect=[limited, _ResponseStream()])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="rate-limit-fallback", client=client)
    llm._messages.append({"role": "user", "content": "Thank you"})
    llm._can_speak_without_knowledge = lambda *_args: True
    llm.push_frame = AsyncMock()
    try:
        await llm._stream_response(FrameDirection.DOWNSTREAM)
        assert create.await_count == 2
        assert create.await_args_list[0].kwargs["model"] == "primary-model"
        assert create.await_args_list[1].kwargs["model"] == "fallback-model"
        assert llm._messages[-1]["content"] == "Sure, we can continue."
    finally:
        await llm.cleanup()


@pytest.mark.asyncio
async def test_groq_429_without_configured_fallback_is_not_blindly_retried(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_MODEL", "primary-model")
    monkeypatch.setattr(groq_adapters.settings, "GROQ_FALLBACK_MODEL", "")
    limited = RuntimeError("rate limited")
    limited.status_code = 429
    create = AsyncMock(side_effect=limited)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="rate-limit-no-retry", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Thank you"})
    llm._can_speak_without_knowledge = lambda *_args: True
    llm.push_frame = AsyncMock()
    try:
        await llm._stream_response(FrameDirection.DOWNSTREAM)
        assert create.await_count == 1
        spoken = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
        assert spoken == ["I couldn’t finish that answer just now. Would you like me to continue?"]
    finally:
        await llm.cleanup()


class FakeVAD:
    def process_chunk(self, _pcm):
        return [
            VADEvent(True, "SPEECH_STARTED", 0.9),
            VADEvent(False, "SPEECH_ENDED", 0.0, speech_buffer=b"\x01\x00" * 320),
        ]


def test_groq_adapter_fails_closed_without_api_key(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_API_KEY", "")
    with pytest.raises(RuntimeError, match="GROQ_API_KEY is required"):
        groq_adapters._new_groq_client()


def test_per_call_vad_reuses_startup_warmed_onnx_session(monkeypatch):
    session = object()
    monkeypatch.setattr(vad_module, "_SHARED_ONNX_SESSION", session)

    detector = vad_module.SileroVADDetector()
    detector._init_model()

    assert detector._onnx_session is session
    assert detector._init_attempted is True


@pytest.mark.asyncio
async def test_groq_whisper_processor_queues_pcm_and_emits_final_transcript():
    client = SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(
                create=AsyncMock(return_value=SimpleNamespace(text="Namaste, Riya."))
            )
        ),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="call-1", client=client, vad=FakeVAD())
    stt.push_frame = AsyncMock()
    stt.push_error = AsyncMock()
    stt._utterance_queue = asyncio.Queue(maxsize=2)
    worker = asyncio.create_task(stt._transcription_worker())

    try:
        await stt.process_frame(
            InputAudioRawFrame(b"\x00\x00" * 320, sample_rate=16000, num_channels=1),
            FrameDirection.DOWNSTREAM,
        )
        await asyncio.wait_for(stt._utterance_queue.join(), timeout=1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    request = client.audio.transcriptions.create.await_args.kwargs
    filename, wav_bytes, content_type = request["file"]
    assert filename.endswith(".wav")
    assert content_type == "audio/wav"
    with wave.open(io.BytesIO(wav_bytes), "rb") as audio:
        assert audio.getnchannels() == 1
        assert audio.getframerate() == 16000
        assert audio.getsampwidth() == 2
    pushed = [call.args[0] for call in stt.push_frame.await_args_list]
    assert not any(isinstance(frame, InterruptionFrame) for frame in pushed)
    transcript = next(frame for frame in pushed if isinstance(frame, TranscriptionFrame))
    assert transcript.text == "Namaste, Riya."
    assert transcript.finalized is True
    stt.client.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("audio_playing, expected_interruptions", [(False, 0), (True, 1)])
async def test_groq_stt_interrupts_only_while_agent_audio_is_playing(
    audio_playing, expected_interruptions
):
    class StartOnlyVAD:
        def process_chunk(self, _pcm):
            return [VADEvent(True, "SPEECH_STARTED", 0.9)] + [
                VADEvent(True, None, 0.9) for _ in range(12)
            ]

    stt = GroqWhisperSTTProcessor(
        call_id="barge-in-state", client=SimpleNamespace(close=AsyncMock()), vad=StartOnlyVAD()
    )
    stt.push_frame = AsyncMock()
    playback_state = {"playback_until": 0.0}
    tracker = PlivoAudioPlaybackStateProcessor(playback_state)
    tracker.push_frame = AsyncMock()
    stt.configure_audio_playback_state(playback_state)

    if audio_playing:
        await tracker.process_frame(
            TTSAudioRawFrame(audio=b"\x00\x00" * 16000, sample_rate=16000, num_channels=1),
            FrameDirection.DOWNSTREAM,
        )
        assert playback_state["playback_until"] > groq_adapters.time.monotonic()
    await stt.process_frame(
        InputAudioRawFrame(b"\x00\x00" * 320, sample_rate=16000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    pushed = [call.args[0] for call in stt.push_frame.await_args_list]
    assert sum(isinstance(frame, InterruptionFrame) for frame in pushed) == expected_interruptions

    if audio_playing:
        await tracker.process_frame(TTSStoppedFrame(context_id="turn-1"), FrameDirection.DOWNSTREAM)
        assert playback_state["playback_until"] > groq_adapters.time.monotonic()
        await tracker.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        assert playback_state["playback_until"] == 0.0


@pytest.mark.asyncio
async def test_groq_whisper_uses_dynamic_context_without_forcing_auto_language(monkeypatch):
    monkeypatch.setattr(settings, "STT_LANGUAGE", "auto")
    client = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=SimpleNamespace(
            create=AsyncMock(return_value=SimpleNamespace(text="Danish asked about Sequor.")),
        )),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="stt-context", client=client, vad=FakeVAD())
    stt.configure_call_context(
        company_name="VVnT Sequor", lead_name="Danish", domain_terms=["customer analytics"],
    )
    stt.push_frame = AsyncMock()
    stt._utterance_queue = asyncio.Queue(maxsize=2)
    worker = asyncio.create_task(stt._transcription_worker())
    try:
        await stt.process_frame(
            InputAudioRawFrame(b"\x00\x00" * 320, sample_rate=16000, num_channels=1),
            FrameDirection.DOWNSTREAM,
        )
        await asyncio.wait_for(stt._utterance_queue.join(), timeout=1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    request = client.audio.transcriptions.create.await_args.kwargs
    assert "VVnT Sequor" in request["prompt"]
    assert "Danish" in request["prompt"]
    assert "customer analytics" in request["prompt"]
    assert "language" not in request  # auto remains genuinely multilingual


def test_groq_ambiguous_transcripts_and_stray_bye_are_not_hangup_intent():
    llm = GroqStreamingLLMProcessor(call_id="ambiguous-intent", client=object())
    assert llm._transcript_needs_clarification("Amen.", "en")
    for fragment in ("Sq.", "Sikor.", "Sqn.", "Uh, sq."):
        assert llm._transcript_needs_clarification(fragment, "en")
    for fragment in ("Summit.", "and Dishonored.", "and VVNC.", "and VVN."):
        assert llm._transcript_needs_clarification(fragment, "en")
    assert llm._transcript_needs_clarification("مرحبا", "ur")
    assert llm._transcript_needs_clarification("你好，请问价格？", "zh")
    assert llm._transcript_needs_clarification("こんにちは", "ja")
    assert llm._transcript_needs_clarification("안녕하세요", "ko")
    assert not llm._transcript_needs_clarification("How many years since 2021?", "en")
    assert not llm._transcript_needs_clarification("haan", "en")
    assert not llm._transcript_needs_clarification("Sqn. Bye.", "en")
    assert not GroqStreamingLLMProcessor._caller_explicitly_requested_hangup("Bye, be at the call.")
    assert GroqStreamingLLMProcessor._caller_explicitly_requested_hangup("Bye")
    assert GroqStreamingLLMProcessor._caller_explicitly_requested_hangup("Sqn. Bye.")
    assert GroqStreamingLLMProcessor._caller_explicitly_requested_hangup("Goodbye, I have to go now.")
    for acknowledgement in ("Thank you", "Thanks", "Okay", "Okay, thank you", "Hello"):
        assert not GroqStreamingLLMProcessor._caller_explicitly_requested_hangup(acknowledgement)
    assert GroqStreamingLLMProcessor._caller_explicitly_requested_hangup("Thank you. Take care.")


def test_groq_persona_gender_corrects_first_person_hindi_and_hinglish():
    female = GroqStreamingLLMProcessor(call_id="gender-f", client=object())
    female.configure_call_identity(agent_name="Riya", gender="female", company_name="VVnT Sequor")
    assert female._normalize_persona_gender("मैं मदद करूँगा। Main madad karunga.") == (
        "मैं मदद करूँगी। Main madad karungi."
    )
    assert "करूँगी" in female._system_prompt("hi")
    assert "करूँगा" not in female._system_prompt("hi")

    male = GroqStreamingLLMProcessor(call_id="gender-m", client=object())
    male.configure_call_identity(agent_name="Arjun", gender="male", company_name="VVnT Sequor")
    assert male._normalize_persona_gender("मैं मदद करूँगी। Main madad karungi.") == (
        "मैं मदद करूँगा। Main madad karunga."
    )
    assert "करूँगा" in male._system_prompt("hi")


def test_groq_female_persona_repairs_past_agreement_and_gender_slash_forms():
    llm = GroqStreamingLLMProcessor(call_id="female-language-polish", client=object())
    llm.configure_call_identity(agent_name="runtime", gender="female", company_name="runtime")
    assert llm._normalize_persona_gender("\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u092f\u093e\u0964") == (
        "\u092e\u0948\u0902 \u0938\u092e\u091d \u0917\u0908\u0964"
    )
    assert llm._normalize_persona_gender(
        "\u092e\u0948\u0902 \u092a\u093e \u0930\u0939\u093e/\u0930\u0939\u0940 \u0939\u0942\u0901"
    ) == "\u092e\u0948\u0902 \u092a\u093e \u0930\u0939\u0940 \u0939\u0942\u0901"


def test_groq_language_detection_holds_active_language_on_foreign_stt_language_label():
    assert groq_adapters._transcription_language("o el disco.", "es", "hi") == "hi"
    assert groq_adapters._transcription_language("o el disco.", "es", "en") == "en"


def test_groq_phone_prompt_keeps_answers_concise_without_weakening_grounding():
    llm = GroqStreamingLLMProcessor(call_id="phone-pacing", client=object())
    prompt = llm._system_prompt("en")
    assert "at most two useful details" in prompt
    assert "avoid repeating information already given" in prompt
    assert "Never invent company facts, prices, dates, or commitments" in prompt
    assert "Never emit parenthetical cues, bracketed directions, or stage directions" in prompt
    assert "Ask at most one clear follow-up question per turn" in prompt
    assert "usually two short sentences, never more than three" in prompt
    assert "Never say a follow-up was recorded unless a tool confirms it" in prompt


def test_groq_inbound_prompt_uses_caller_initiated_conversation_and_runtime_name():
    llm = GroqStreamingLLMProcessor(call_id="inbound-tone", client=object())
    llm.configure_call_identity(
        agent_name="Riya", gender="female", company_name="Runtime Organization", direction="inbound"
    )
    prompt = llm._system_prompt("hi")
    assert "the caller contacted the organization" in prompt
    assert "Do not say you called them" in prompt
    assert "Runtime Organization" in prompt and "Riya" in prompt
    assert "Use grammatically feminine Hindi phrasing" in prompt


def test_groq_outbound_prompt_keeps_english_sticky_after_short_acknowledgements():
    llm = GroqStreamingLLMProcessor(call_id="english-language-stickiness", client=object())
    llm.configure_call_identity(
        agent_name="Runtime Agent", gender="female", company_name="Runtime Company", direction="outbound"
    )
    prompt = llm._system_prompt("en")

    assert "Active response language for this turn: en" in prompt
    assert "Keep the established caller language across turns" in prompt
    assert "Do not switch languages because of a brief acknowledgement" in prompt
    assert "Switch only when the caller explicitly requests a language" in prompt
    assert "Do not alternate languages unprompted" in prompt


def test_groq_outbound_service_first_sales_guidance_uses_runtime_identity_and_kb():
    llm = GroqStreamingLLMProcessor(call_id="outbound-sales", client=object())
    llm.configure_call_identity(agent_name="Runtime Agent", gender="female", company_name="Runtime Company", direction="outbound")
    prompt = llm._system_prompt("hi")
    assert "Runtime Company" in prompt and "Runtime Agent" in prompt
    assert "consultative sales representative" in prompt
    assert "request permission to continue" in prompt
    assert "assessment, implementation and managed services" in prompt
    assert "where supported by the evidence" in prompt and "evidence-backed benefit" in prompt
    assert "caller actually said" in prompt and "Respect a refusal" in prompt
    llm.configure_call_identity(agent_name="Runtime Agent", gender="female", company_name="Runtime Company", direction="inbound")
    assert "consultative sales representative" not in llm._system_prompt("hi")


@pytest.mark.asyncio
@pytest.mark.parametrize("language_request,expected_language,reply", [
    ("Please speak English.", "en", "Sure, we can continue in English."),
    ("Please speak Hindi.", "hi", "जी, हम हिंदी में बात करते हैं।"),
])
async def test_groq_outbound_sales_switches_next_turn_language_without_losing_requirements(
    language_request, expected_language, reply,
):
    create = AsyncMock(return_value=FakeChatStream([reply]))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())
    llm = GroqStreamingLLMProcessor(call_id="sales-language", client=client)
    llm._messages.extend([
        {"role": "user", "content": "We need a cybersecurity assessment."},
        {"role": "assistant", "content": "Which systems need to be assessed?"},
    ])
    llm.push_frame = AsyncMock()
    await llm.process_frame(TranscriptionFrame(
        text=language_request, user_id="sales-language", timestamp="now", finalized=True,
    ), FrameDirection.DOWNSTREAM)
    await llm._response_task
    messages = create.await_args.kwargs["messages"]
    assert f"Default voice language: {expected_language}" in messages[0]["content"]
    assert "immediately in the very next reply" in messages[0]["content"]
    assert any(item.get("content") == "We need a cybersecurity assessment." for item in messages)
    assert llm._turn_language == expected_language
    assert not any(isinstance(call.args[0], PlivoHangupRequestedFrame) for call in llm.push_frame.await_args_list)


@pytest.mark.asyncio
async def test_groq_outbound_permission_turn_retrieves_service_overview_evidence():
    response = "Our cybersecurity assessment reviews security risks. Which systems are you reviewing?"
    create = AsyncMock(return_value=FakeChatStream([response]))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())
    llm = GroqStreamingLLMProcessor(call_id="sales-overview", client=client)
    llm.configure_call_identity(agent_name="Runtime Agent", gender="female", company_name="Runtime Company", direction="outbound")
    llm._messages.append({"role": "user", "content": "Hello"})
    retrieval = AsyncMock(return_value={"knowledge": [{
        "content": "Our cybersecurity assessment reviews security risks.", "score": 1.0,
        "document_id": "tenant-source",
    }], "call_context": {"company_name": "Runtime Company"}})
    llm.configure_grounding_provider(retrieval)
    llm.push_frame = AsyncMock()
    await llm._stream_response(FrameDirection.DOWNSTREAM)
    retrieval.assert_awaited_once()
    query = retrieval.await_args.args[0]
    assert "Runtime Company" in query and "services" in query
    context = create.await_args.kwargs["messages"][1]["content"]
    assert "tenant-source" in context and "Our cybersecurity assessment reviews security risks." in context
    spoken = " ".join(call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame))
    assert "assessment" in spoken


def test_groq_prompt_keeps_hindi_response_language_when_evidence_is_english():
    llm = GroqStreamingLLMProcessor(call_id="hindi-evidence-language", client=object())
    prompt = llm._system_prompt("hi")
    assert "answer Hindi or Hinglish questions in Hindi/Hinglish even when retrieved evidence is written in English" in prompt


def test_groq_rejects_subtitle_credit_noise_but_keeps_real_service_questions():
    llm = GroqStreamingLLMProcessor(call_id="subtitle-noise", client=object())
    assert llm._transcript_needs_clarification("Subtitles by Amara.org", "en")
    assert llm._transcript_needs_clarification("captions by volunteer", "en")
    assert not llm._transcript_needs_clarification("What services do you provide?", "en")


def test_vvnt_stt_context_hints_cover_domain_vocabulary():
    hints = groq_adapters.GroqWhisperSTTProcessor._clean_context_hints(
        settings.GROQ_STT_CONTEXT_HINTS.split(",")
    )
    folded = {item.casefold() for item in hints}
    assert {"dpdpa", "iso 27001", "iso 27701", "soc 2", "hiring", "meeting"} <= folded


def test_groq_grounding_accepts_mapping_items_and_keeps_abstention_for_empty_evidence():
    evidence = UserDict({
        "content": "The organization was founded by its original leadership team.",
        "score": 0.41,
        "document_id": "tenant-scoped-source",
    })
    usable = GroqStreamingLLMProcessor._usable_grounding_items((evidence,))
    assert usable == [dict(evidence)]
    assert GroqStreamingLLMProcessor._usable_grounding_items([UserDict({"content": "", "score": 1})]) == []

    assert GroqStreamingLLMProcessor._response_is_verbatim_supported(
        "The organization was founded by its original leadership team.",
        usable,
        {},
    )
    assert not GroqStreamingLLMProcessor._response_is_verbatim_supported(
        "The organization was founded in a specific year.",
        [],
        {},
    )


@pytest.mark.parametrize("gender", ["female", "male"])
def test_groq_deterministic_hindi_fallbacks_are_natural_for_resolved_profile(gender):
    llm = GroqStreamingLLMProcessor(call_id="fallback-profile", client=object())
    llm.configure_call_identity(agent_name="runtime", gender=gender, company_name="runtime")
    llm._messages.append({"role": "user", "content": "\u092e\u0941\u091d\u0947 \u092c\u0924\u093e\u0907\u090f"})

    technical = llm._technical_failure_response()
    abstention = llm._fallback_response()
    assert "\u0906 \u0930\u0939\u0940 \u0939\u0948" in technical
    assert "\u092c\u0924\u093e\u0907\u090f" in technical
    assert "\u0935\u093f\u0936\u094d\u0935\u0938\u0928\u0940\u092f \u091c\u093e\u0928\u0915\u093e\u0930\u0940" in abstention
    assert "/" not in technical + abstention


@pytest.mark.asyncio
@pytest.mark.parametrize("gender", ["female", "male"])
async def test_groq_deterministic_hindi_clarification_respects_profile_without_caller_gender_assumption(gender):
    llm = GroqStreamingLLMProcessor(call_id="clarification-profile", client=object())
    llm.configure_call_identity(agent_name="runtime", gender=gender, company_name="runtime")
    llm._turn_language = "hi"
    llm._messages.append({"role": "user", "content": "\u092e\u0941\u091d\u0947 \u092c\u0924\u093e\u0907\u090f"})
    llm.push_frame = AsyncMock()

    await llm._clarify_unclear_transcript(FrameDirection.DOWNSTREAM)
    response = llm._messages[-1]["content"]
    assert "\u092b\u093f\u0930 \u092c\u0924\u093e\u0907\u090f" in response
    assert "/" not in response
    assert "Main yahin hoon" not in response


def test_groq_prompt_handles_date_only_meeting_requests_and_greeting_acknowledgements():
    llm = GroqStreamingLLMProcessor(call_id="scheduling-guidance", client=object())
    prompt = llm._system_prompt("en")
    assert "positive greeting, acknowledgement, or brief affirmation is not a callback or meeting request" in prompt
    assert "clear date but no time" in prompt
    assert "offer only returned local-time slots" in prompt
    assert "never use schedule_callback to fulfill a meeting" in prompt


def test_groq_intro_guidance_uses_runtime_identity_without_false_human_claims():
    llm = GroqStreamingLLMProcessor(call_id="dynamic-intro", client=object())
    llm.configure_call_identity(
        agent_name="Configured Agent", gender="female", company_name="Configured Organization"
    )
    prompt = llm._system_prompt("en")
    assert "You are Configured Agent, calling on behalf of Configured Organization" in prompt
    assert "Introduce yourself naturally by the configured agent identity" in prompt
    assert "Do not claim to be human" in prompt


def test_groq_prompt_anchors_timeline_math_to_current_date_and_plurality():
    from datetime import date

    llm = GroqStreamingLLMProcessor(call_id="timeline", client=object())
    prompt = llm._system_prompt("en")
    assert date.today().isoformat() in prompt
    assert "Calculate elapsed years from actual calendar dates" in prompt
    assert "one year; two or more years" in prompt


@pytest.mark.asyncio
async def test_groq_unclear_post_greeting_turn_gets_one_clarification_without_llm_call():
    llm = GroqStreamingLLMProcessor(call_id="unclear-turn", client=object())
    llm._turn_language = "hi"
    llm._stream_response = AsyncMock()
    llm.push_frame = AsyncMock()
    await llm.process_frame(
        TranscriptionFrame(text="Amen.", user_id="unclear-turn", timestamp="now", language="en", finalized=True),
        FrameDirection.DOWNSTREAM,
    )
    assert llm._response_task is None
    llm._stream_response.assert_not_awaited()
    frame = llm.push_frame.await_args.args[0]
    assert isinstance(frame, TTSSpeakFrame)
    assert "clear nahi aayi" in frame.text
    assert not any(m.get("role") == "user" and m.get("content") == "Amen." for m in llm._messages)


@pytest.mark.asyncio
async def test_groq_repeated_unclear_turns_do_not_repeat_filler():
    llm = GroqStreamingLLMProcessor(call_id="unclear-no-loop", client=object())
    llm._turn_language = "en"
    llm.push_frame = AsyncMock()
    await llm._clarify_unclear_transcript(FrameDirection.DOWNSTREAM)
    await llm._clarify_unclear_transcript(FrameDirection.DOWNSTREAM)
    assert llm.push_frame.await_count == 1


@pytest.mark.parametrize(("gender", "expected"), [("female", "रही"), ("male", "रहा")])
@pytest.mark.asyncio
async def test_groq_ambiguous_hangup_clarification_uses_per_call_gender(gender, expected):
    llm = GroqStreamingLLMProcessor(call_id=f"gender-{gender}", client=object())
    llm.configure_call_identity(agent_name="Riya", gender=gender, company_name="VVnT Sequor")
    llm._turn_language = "hi"
    llm._messages.append({"role": "user", "content": "\u0905\u092e\u0947\u0928"})
    llm.push_frame = AsyncMock()
    await llm._speak_ambiguous_hangup_clarification(
        FrameDirection.DOWNSTREAM, resolved_tool_id="ambiguous-tool",
    )
    assert expected in llm.push_frame.await_args.args[0].text


@pytest.mark.asyncio
async def test_groq_audio_after_greeting_reaches_stt_and_llm_for_multiple_turns(monkeypatch):
    async def no_processor_queue(self, _frame, _direction):
        return None

    monkeypatch.setattr(FrameProcessor, "process_frame", no_processor_queue)

    class RepeatingVAD:
        def process_chunk(self, pcm):
            return [
                VADEvent(True, "SPEECH_STARTED", 0.9),
                VADEvent(False, "SPEECH_ENDED", 0.0, speech_buffer=pcm),
            ]

    transcription_create = AsyncMock(side_effect=[
        SimpleNamespace(text="Hello, I need help."),
        SimpleNamespace(text="Please tell me about pricing."),
    ])
    stt_client = SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(create=transcription_create)
        ),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(
        call_id="post-greeting-call", client=stt_client, vad=RepeatingVAD()
    )
    stt._utterance_queue = asyncio.Queue(maxsize=2)

    chat_create = AsyncMock(side_effect=[
        FakeChatStream(["Hello! I can help."]),
        FakeChatStream(["I can explain the pricing."]),
    ])
    llm_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=chat_create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="post-greeting-call", client=llm_client)
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [{"content": "We can help with product questions and pricing.", "score": 1.0}],
        "call_context": {},
    }))
    stt_frames = []
    llm_frames = []

    async def forward_stt_frame(frame, direction):
        stt_frames.append(frame)
        await llm.process_frame(frame, direction)

    async def capture_llm_frame(frame, _direction):
        llm_frames.append(frame)

    stt.push_frame = AsyncMock(side_effect=forward_stt_frame)
    llm.push_frame = AsyncMock(side_effect=capture_llm_frame)
    transcription_worker = asyncio.create_task(stt._transcription_worker())
    try:
        for expected_turn_count in (1, 2):
            # Simulate two caller turns received after cached greeting playback.
            await stt.process_frame(
                InputAudioRawFrame(b"\x20\x00" * 512, sample_rate=16000, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
            await asyncio.wait_for(stt._utterance_queue.join(), timeout=1)
            async with asyncio.timeout(1):
                while chat_create.await_count < expected_turn_count:
                    await asyncio.sleep(0)
                await asyncio.sleep(0.01)

        assert transcription_create.await_count == 2
        assert chat_create.await_count == 2
        assert [message["content"] for message in llm._messages if message["role"] == "user"] == [
            "Hello, I need help.",
            "Please tell me about pricing.",
        ]
        assert [frame.text for frame in llm_frames if isinstance(frame, TTSSpeakFrame)] == [
            "Hello! I can help.", "I can explain the pricing."
        ]
        # VAD onsets alone do not interrupt; the focused state test covers barge-in
        # while outbound Piper audio is actually flowing.
        assert sum(isinstance(frame, InterruptionFrame) for frame in stt_frames) == 0
    finally:
        transcription_worker.cancel()
        await asyncio.gather(transcription_worker, return_exceptions=True)
        await stt_client.close()
        await llm_client.close()


@pytest.mark.asyncio
async def test_groq_stt_api_failure_emits_retry_prompt_without_ending_call(monkeypatch):
    monkeypatch.setattr(settings, "STT_LANGUAGE", "auto")
    client = SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(
                create=AsyncMock(side_effect=RuntimeError("temporary STT failure"))
            )
        ),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="stt-recovery", client=client, vad=FakeVAD())
    stt.push_frame = AsyncMock()
    stt.push_error = AsyncMock()

    await stt._transcribe(b"\x01\x00" * 320, FrameDirection.DOWNSTREAM)

    emitted = [call.args[0] for call in stt.push_frame.await_args_list]
    assert len(emitted) == 1
    assert isinstance(emitted[0], TTSSpeakFrame)
    assert any(
        phrase in emitted[0].text.casefold()
        for phrase in ("say that again", "ek baar phir kahenge", "\u092b\u093f\u0930 \u0915\u0939\u093f\u090f")
    )
    assert not any(isinstance(frame, EndFrame) for frame in emitted)
    stt.push_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_consecutive_stt_failures_do_not_repeat_reengagement_filler():
    stt = GroqWhisperSTTProcessor(call_id="stt-no-repeat", client=object(), vad=FakeVAD())
    stt.push_frame = AsyncMock()
    await stt._emit_retry_prompt(FrameDirection.DOWNSTREAM)
    await stt._emit_retry_prompt(FrameDirection.DOWNSTREAM)
    assert stt.push_frame.await_count == 1


@pytest.mark.asyncio
async def test_groq_stt_empty_transcript_prompts_repeat_without_ending_call():
    client = SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(
                create=AsyncMock(return_value=SimpleNamespace(text="  "))
            )
        ),
        close=AsyncMock(),
    )
    stt = GroqWhisperSTTProcessor(call_id="empty-transcript", client=client, vad=FakeVAD())
    stt.push_frame = AsyncMock()

    await stt._transcribe(b"\x01\x00" * 320, FrameDirection.DOWNSTREAM)

    emitted = [call.args[0] for call in stt.push_frame.await_args_list]
    assert len(emitted) == 1
    assert isinstance(emitted[0], TTSSpeakFrame)
    assert not any(isinstance(frame, EndFrame) for frame in emitted)


@pytest.mark.asyncio
async def test_groq_whisper_rejects_non_16khz_or_multichannel_audio():
    client = SimpleNamespace(close=AsyncMock())
    stt = GroqWhisperSTTProcessor(call_id="call-1", client=client, vad=FakeVAD())
    with pytest.raises(ValueError, match="mono 16 kHz"):
        await stt.process_frame(
            InputAudioRawFrame(b"\x00\x00" * 320, sample_rate=8000, num_channels=1),
            FrameDirection.DOWNSTREAM,
        )


class FakeChatStream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = AsyncMock()

    def __aiter__(self):
        async def generate():
            for text in self.chunks:
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=text))]
                )
        return generate()

    async def close(self):
        await self.closed()


@pytest.mark.asyncio
async def test_groq_llm_streams_text_deltas_as_piper_speak_frames():
    stream = FakeChatStream(["Namaste! ", "Main Riya hoon."])
    create = AsyncMock(return_value=stream)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="call-1", client=client)
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [{"content": "Namaste! Main Riya hoon.", "score": 1.0}], "call_context": {},
    }))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    create.assert_awaited_once()
    assert create.await_args.kwargs["stream"] is True
    assert create.await_args.kwargs["extra_body"] == {
        "reasoning_effort": "low",
        "reasoning_format": "hidden",
        "max_completion_tokens": 400,
    }
    assert "max_tokens" not in create.await_args.kwargs
    assert create.await_args.kwargs["messages"][-1]["role"] == "system"
    pushed = [call.args[0] for call in llm.push_frame.await_args_list]
    assert all(isinstance(frame, TTSSpeakFrame) for frame in pushed)
    assert [frame.text for frame in pushed] == ["Namaste! Main Riya hoon."]
    stream.closed.assert_awaited_once()
    assert llm._messages[-1] == {"role": "assistant", "content": "Namaste! Main Riya hoon."}


@pytest.mark.asyncio
async def test_groq_gpt_oss_post_greeting_turn_accepts_structured_text_deltas():
    class GPTOSSConversationStream:
        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=[
                    {"type": "text", "text": "The caller greeted Riya."},
                    {"type": "reasoning", "text": "must not be spoken"},
                ]))])
            return generate()

        async def close(self):
            return None

    create = AsyncMock(return_value=GPTOSSConversationStream())
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="post-greeting", client=client)
    llm._messages.append({"role": "assistant", "content": "Hi, this is Riya."})
    llm._messages.append({"role": "user", "content": "What did I say?"})
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [{"content": "The caller greeted Riya.", "score": 1.0}],
        "call_context": {},
    }))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    assert create.await_count == 1
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == ["The caller greeted Riya."]
    assert llm._messages[-1] == {
        "role": "assistant", "content": "The caller greeted Riya."
    }


@pytest.mark.asyncio
async def test_groq_multi_turn_conversation_keeps_history_without_false_grounding_rejection():
    first_response = "I'm doing well, thanks for asking."
    second_response = "I said I'm doing well, thanks for asking."
    create = AsyncMock(side_effect=[
        FakeChatStream([first_response]),
        FakeChatStream([second_response]),
    ])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="multi-turn-continuity", client=client)
    llm._messages.extend([
        {"role": "assistant", "content": "Hi, this is Riya from VVnT Sequor."},
        {"role": "user", "content": "Hi, how are you?"},
    ])
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [], "call_context": {"company_name": "VVnT Sequor"},
    }))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)
    llm._messages.append({"role": "user", "content": "What did you just say?"})
    await llm._stream_response(FrameDirection.DOWNSTREAM)

    second_request = create.await_args_list[1].kwargs["messages"]
    assert any(message.get("content") == first_response for message in second_request)
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == [first_response, second_response]
    assert llm._messages[-1] == {"role": "assistant", "content": second_response}


@pytest.mark.asyncio
async def test_groq_grounding_abstains_without_repeating_previous_abstention():
    stream = FakeChatStream(["Our office is open until six."])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="grounding-abstention", client=client)
    llm._messages.extend([
        {"role": "assistant", "content": "I don't have verified business information about that right now."},
        {"role": "user", "content": "What time does the office close?"},
    ])
    llm.configure_grounding_provider(AsyncMock(return_value={"knowledge": [], "call_context": {}}))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert len(spoken) == 1
    assert spoken[0] != llm._messages[-3]["content"]
    assert spoken[0] not in {"Our office is open until six."}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_text", "response"),
    [
        ("Hi, how are you?", "I'm well, thank you for asking. How are you today?"),
        ("What is an API?", "An API lets software systems communicate with each other."),
        ("Hello, how is your day?", "It's going well, thanks for asking."),
    ],
)
async def test_groq_conversational_turn_with_call_context_is_not_verbatim_rejected(user_text, response):
    stream = FakeChatStream([response])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="conversational-grounding", client=client)
    llm._messages.extend([
        {"role": "assistant", "content": "Hi, this is Riya from VVnT Sequor."},
        {"role": "user", "content": user_text},
    ])
    provider = (
        AsyncMock(side_effect=RuntimeError("isolated retrieval failure"))
        if user_text.startswith("Hello")
        else AsyncMock(return_value={
            "knowledge": [],
            "call_context": {"company_name": "VVnT Sequor"},
        })
    )
    llm.configure_grounding_provider(provider)
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert " ".join(spoken) == response
    assert all(part.endswith((".", "?", "!")) for part in spoken)
    assert llm._messages[-1] == {"role": "assistant", "content": response}


@pytest.mark.asyncio
async def test_groq_post_greeting_turn_uses_serialized_approved_call_context():
    approved_value = datetime(2026, 12, 1, 18, 0, 0)
    expected = str(approved_value)
    stream = FakeChatStream([expected])
    create = AsyncMock(return_value=stream)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="context-grounding", client=client)
    llm._messages.extend([
        {"role": "assistant", "content": "Hello, this is Riya."},
        {"role": "user", "content": "When does the office close?"},
    ])
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [],
        "call_context": {"office_closes_at": approved_value},
    }))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    request_messages = create.await_args.kwargs["messages"]
    grounding_prompt = request_messages[1]["content"]
    assert expected in grounding_prompt
    assert '"identity_and_call_context"' in grounding_prompt
    assert '"retrieved_knowledge_available": false' in grounding_prompt
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == [expected]


@pytest.mark.asyncio
async def test_groq_llm_empty_or_whitespace_response_emits_spoken_fallback():
    stream = FakeChatStream(["  \t  "])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="empty-response", client=client)
    llm._messages.append({"role": "user", "content": "Haan, mujhe thodi help chahiye."})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert len(frames) == 1
    assert isinstance(frames[0], TTSSpeakFrame)
    assert frames[0].text.strip()
    assert llm._messages[-1] == {"role": "assistant", "content": frames[0].text}
    stream.closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_groq_language_switch_request_continues_without_hangup():
    stream = FakeChatStream(["Bilkul, ab hum Hindi mein baat karte hain."])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="language-switch", client=client)
    llm._messages.append({"role": "user", "content": "Could we switch back to Hindi, please?"})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    prompt = client.chat.completions.create.await_args.kwargs["messages"][0]["content"]
    assert "a language or script preference is never a reason to end" in prompt
    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert frames and all(isinstance(frame, TTSSpeakFrame) for frame in frames)
    assert not any(isinstance(frame, PlivoHangupRequestedFrame) for frame in frames)


@pytest.mark.asyncio
async def test_groq_llm_clarifies_ambiguous_callback_without_phrase_triggered_action():
    stream = FakeChatStream(["Bilkul, main baad mein call karungi. Aap kis din aur kis waqt free honge?"])
    create = AsyncMock(return_value=stream)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    schedule = AsyncMock(return_value={"scheduled": True})
    llm = GroqStreamingLLMProcessor(call_id="callback-clarify", client=client)
    llm.configure_call_actions(schedule_callback_handler=schedule)
    llm._messages.append({"role": "user", "content": "Abhi busy hoon, baad mein baat karna."})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    prompt = create.await_args.kwargs["messages"][0]["content"]
    assert "everyday spoken Indian" in prompt
    assert "normal bolchal" in prompt
    assert "avoid currency symbols, dense digit strings" in prompt
    assert "never from an isolated trigger word or phrase" in prompt
    assert "Do not guess what a relative day or vague time means" in prompt
    assert "one thought and usually one or two short sentences" in prompt
    assert "answer that question first using the relevant tenant-scoped retrieved knowledge" in prompt
    assert "Do not replace an information answer with a meeting or callback offer" in prompt
    assert "identities come only from runtime context" in prompt
    schedule.assert_not_awaited()
    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert frames and all(isinstance(frame, TTSSpeakFrame) for frame in frames)
    assert not any(isinstance(frame, PlivoHangupRequestedFrame) for frame in frames)


@pytest.mark.asyncio
async def test_groq_llm_uses_structured_callback_intent_and_closes_after_confirmation():
    arguments = (
        '{"callback_at_iso":"2026-12-01T15:30:00+05:30",'
        '"reason":"caller busy","spoken_confirmation":"Theek hai, main uss waqt call karungi.",'
        '"unavailable_text":"Abhi callback arrange nahi hua."}'
    )

    class ToolStream:
        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(
                        index=0,
                        id="tool-callback-1",
                        function=SimpleNamespace(name="schedule_callback", arguments=arguments),
                    )],
                ))])
            return generate()

        async def close(self):
            return None

    create = AsyncMock(return_value=ToolStream())
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    schedule = AsyncMock(return_value={"scheduled": True})
    llm = GroqStreamingLLMProcessor(call_id="callback-call", client=client)
    llm.configure_call_actions(schedule_callback_handler=schedule)
    llm._messages.append({"role": "user", "content": "I am busy, call me tomorrow afternoon."})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    assert create.await_args.kwargs["tool_choice"] == "auto"
    assert {tool["function"]["name"] for tool in create.await_args.kwargs["tools"]} == {
        "check_calendar", "book_meeting", "schedule_callback", "end_call"
    }
    schedule.assert_awaited_once_with(
        callback_at_iso="2026-12-01T15:30:00+05:30",
        reason="caller busy",
    )
    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert isinstance(frames[0], TTSSpeakFrame)
    assert frames[0].text == "Theek hai, main uss waqt call karungi."
    assert isinstance(frames[1], PlivoHangupRequestedFrame)
    assert llm._messages[-1]["content"] == frames[0].text
    tool_call_message = next(message for message in llm._messages if message.get("tool_calls"))
    tool_result = next(message for message in llm._messages if message["role"] == "tool")
    assert tool_result["tool_call_id"] == tool_call_message["tool_calls"][0]["id"]
    assert llm._messages.index(tool_result) == llm._messages.index(tool_call_message) + 1


@pytest.mark.asyncio
async def test_plivo_meeting_tools_bind_only_scheduling_fields_and_require_checked_slot_confirmation():
    slot_start = "2027-01-12T04:30:00+00:00"
    create = AsyncMock(side_effect=[
        FakeChatStream(["Tuesday morning is available; would 10 a.m. suit you?"]),
        FakeChatStream(["Your meeting is confirmed for 10 a.m."]),
    ])
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    check = AsyncMock(return_value={"available": True, "timezone": "Asia/Kolkata", "slots": [
        {"start": slot_start, "end": "2027-01-12T05:00:00+00:00"}
    ]})
    book = AsyncMock(return_value={"booked": True, "start_iso": slot_start,
                                   "duration_minutes": 30, "join_url": "https://meet.example/abc"})
    llm = GroqStreamingLLMProcessor(call_id="plivo-meeting", client=client)
    llm.configure_call_actions(check_calendar_handler=check, book_meeting_handler=book)
    llm._messages.append({"role": "user", "content": "Can we meet next Tuesday?"})
    llm.push_frame = AsyncMock()

    def tool_call(tool_id, name, arguments):
        return {0: {"id": tool_id, "function": {"name": name, "arguments": json.dumps(arguments)}}}

    await llm._handle_call_tool(tool_call("check-1", "check_calendar", {
        "day": "2027-01-12", "duration_minutes": 30,
    }), FrameDirection.DOWNSTREAM)
    check.assert_awaited_once_with(day="2027-01-12", duration_minutes=30)
    assert llm._checked_meeting_slots == {slot_start: 30}
    schemas = {tool["function"]["name"]: tool["function"]["parameters"]["properties"]
               for tool in llm._CALL_ACTION_TOOLS}
    assert set(schemas["check_calendar"]) == {"day", "duration_minutes"}
    assert set(schemas["book_meeting"]) == {"start_iso", "duration_minutes", "title"}
    llm._messages.append({"role": "user", "content": "Yes, that time works. Please book it."})
    await llm._handle_call_tool(tool_call("book-1", "book_meeting", {
        "start_iso": slot_start, "duration_minutes": 30, "title": "Product demo",
    }), FrameDirection.DOWNSTREAM)

    book.assert_awaited_once_with(start_iso=slot_start, duration_minutes=30, title="Product demo")
    assert not {"tenant_id", "lead_id", "email", "call_id", "timezone"}.intersection(
        book.await_args.kwargs
    )
    tool_results = [m for m in llm._messages if m.get("role") == "tool"]
    assert len(tool_results) == 2
    assert llm._checked_meeting_slots == {}
    assert create.await_count == 2


@pytest.mark.asyncio
async def test_calendar_tool_malformed_slots_do_not_escape_as_turn_failure():
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("offline")))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="bad-calendar-shape", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Can we meet next week?"})
    llm.configure_call_actions(check_calendar_handler=AsyncMock(return_value={
        "available": True, "timezone": "Asia/Kolkata", "slots": None,
    }))
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool({0: {
        "id": "check-shape", "function": {"name": "check_calendar", "arguments": {
            "day": "2027-01-12", "duration_minutes": 30,
        }},
    }}, FrameDirection.DOWNSTREAM)

    assert llm._checked_meeting_slots == {}
    tool_result = next(item for item in llm._messages if item.get("role") == "tool")
    assert json.loads(tool_result["content"]) == {
        "available": True, "timezone": "Asia/Kolkata", "slots": None,
    }
    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert any("couldn't confirm" in text.casefold() or "another date" in text.casefold() for text in spoken), repr(spoken)
    assert not any("technical issue" in text.casefold() for text in spoken)


@pytest.mark.asyncio
async def test_invalid_scheduling_arguments_prompt_for_details_instead_of_technical_fallback():
    llm = GroqStreamingLLMProcessor(call_id="invalid-calendar-arguments", client=object())
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Can you check a meeting time?"})
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool({0: {
        "id": "invalid-check", "function": {"name": "check_calendar", "arguments": "{"},
    }}, FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == ["Which date and time would you like me to check?"]
    assert not any("technical issue" in text.casefold() for text in spoken)


@pytest.mark.asyncio
async def test_callback_failure_never_speaks_model_supplied_success_claim():
    llm = GroqStreamingLLMProcessor(call_id="callback-failed", client=object())
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Please call me back tomorrow afternoon."})
    llm.configure_call_actions(schedule_callback_handler=AsyncMock(return_value={
        "scheduled": False, "reason": "not available",
    }))
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool({0: {
        "id": "callback-failed-tool", "function": {"name": "schedule_callback", "arguments": json.dumps({
            "callback_at_iso": "2027-01-12T15:00:00+05:30", "reason": "follow-up",
            "spoken_confirmation": "Your callback is confirmed.",
            "unavailable_text": "Your callback is confirmed.",
        })},
    }}, FrameDirection.DOWNSTREAM)

    spoken = [call.args[0].text for call in llm.push_frame.await_args_list
              if isinstance(call.args[0], TTSSpeakFrame)]
    assert spoken == ["I couldn't confirm that callback. Would another time work for you?"]
    assert not any(isinstance(call.args[0], PlivoHangupRequestedFrame)
                   for call in llm.push_frame.await_args_list)


@pytest.mark.asyncio
async def test_malformed_end_call_arguments_still_close_after_clear_goodbye():
    llm = GroqStreamingLLMProcessor(call_id="bad-end-call-args", client=object())
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Thank you. Take care."})
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool({0: {
        "id": "end-call-invalid", "function": {"name": "end_call", "arguments": "{"},
    }}, FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert isinstance(frames[0], TTSSpeakFrame)
    assert isinstance(frames[1], PlivoHangupRequestedFrame)


@pytest.mark.parametrize("transcript", ["Thank you. Take care.", "Thanks, take care."])
def test_groq_treats_polite_take_care_signoff_as_clear_goodbye(transcript):
    assert GroqStreamingLLMProcessor._caller_explicitly_requested_hangup(transcript)


def test_tool_failure_recovery_does_not_reuse_an_older_booking_result():
    llm = GroqStreamingLLMProcessor(call_id="stale-tool-result", client=object())
    llm._messages.extend([
        {"role": "user", "content": "Can we meet next Tuesday?"},
        {"role": "tool", "content": json.dumps({"available": True, "slots": []})},
        {"role": "assistant", "content": "Which time works?"},
        {"role": "user", "content": "What services do you provide?"},
    ])

    assert llm._tool_outcome_recovery_response() is None


@pytest.mark.asyncio
async def test_plivo_booking_rejects_negative_or_ambiguous_confirmation():
    create = AsyncMock(return_value=FakeChatStream(["Which time would work better for you?"]))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    book = AsyncMock(return_value={"booked": True})
    llm = GroqStreamingLLMProcessor(call_id="plivo-meeting-guard", client=client)
    llm.configure_call_actions(book_meeting_handler=book)
    llm._checked_meeting_slots["2027-01-12T04:30:00+00:00"] = 30
    llm._messages.append({"role": "user", "content": "No, that time does not work."})
    llm.push_frame = AsyncMock()
    call = {0: {"id": "book-guard", "function": {"name": "book_meeting", "arguments": json.dumps({
        "start_iso": "2027-01-12T04:30:00+00:00", "duration_minutes": 30, "title": "Demo",
    })}}}

    await llm._handle_call_tool(call, FrameDirection.DOWNSTREAM)

    book.assert_not_awaited()
    assert any(json.loads(m["content"]).get("booked") is False for m in llm._messages if m.get("role") == "tool")


@pytest.mark.asyncio
async def test_plivo_booking_accepts_equivalent_utc_slot_format_from_calendar_check():
    create = AsyncMock(return_value=FakeChatStream(["Booking confirmed."]))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())
    book = AsyncMock(return_value={"booked": True, "start_iso": "2027-01-12T04:30:00+00:00"})
    llm = GroqStreamingLLMProcessor(call_id="plivo-meeting-utc", client=client)
    llm.configure_call_actions(book_meeting_handler=book)
    llm._checked_meeting_slots["2027-01-12T10:00:00+05:30"] = 30
    llm._messages.append({"role": "user", "content": "Yes, please book that time."})
    llm.push_frame = AsyncMock()
    call = {0: {"id": "book-utc", "function": {"name": "book_meeting", "arguments": json.dumps({
        "start_iso": "2027-01-12T04:30:00Z", "duration_minutes": 30, "title": "Meeting",
    })}}}
    await llm._handle_call_tool(call, FrameDirection.DOWNSTREAM)
    book.assert_awaited_once()


@pytest.mark.asyncio
async def test_meeting_request_cannot_be_persisted_as_callback_and_retries_with_meeting_tools():
    create = AsyncMock(return_value=FakeChatStream(["I will check the available times."]))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    callback = AsyncMock(return_value={"scheduled": True})
    llm = GroqStreamingLLMProcessor(call_id="meeting-vs-callback", client=client)
    llm.configure_call_actions(schedule_callback_handler=callback)
    llm._messages.append({"role": "user", "content": "Can we schedule a 30-minute demo tomorrow?"})
    llm.push_frame = AsyncMock()
    call = {0: {"id": "misrouted-callback", "function": {
        "name": "schedule_callback",
        "arguments": json.dumps({
            "callback_at_iso": "2026-12-10T13:00:00+05:30",
            "reason": "meeting request",
            "spoken_confirmation": "Confirmed",
            "unavailable_text": "Unavailable",
        }),
    }}}

    await llm._handle_call_tool(call, FrameDirection.DOWNSTREAM)

    callback.assert_not_awaited()
    guard_result = next(
        json.loads(message["content"])
        for message in llm._messages
        if message.get("role") == "tool" and message.get("tool_call_id") == "misrouted-callback"
    )
    assert guard_result["scheduled"] is False
    assert "check calendar" in guard_result["reason"]
    assert create.await_count == 1
    assert {tool["function"]["name"] for tool in create.await_args.kwargs["tools"]} >= {
        "check_calendar", "book_meeting"
    }


def test_callback_intent_classifier_separates_meeting_and_return_call_requests():
    assert GroqStreamingLLMProcessor._caller_requests_meeting("Please book a demo for tomorrow")
    assert not GroqStreamingLLMProcessor._caller_requests_callback("Please book a demo for tomorrow")
    assert GroqStreamingLLMProcessor._caller_requests_callback("Could you call me back tomorrow?")


@pytest.mark.asyncio
async def test_llm_failure_after_clear_goodbye_closes_cleanly_without_technical_error():
    create = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="closing-turn-failure", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Thanks, goodbye."})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert isinstance(frames[0], TTSSpeakFrame)
    assert "Thank you" in frames[0].text
    assert isinstance(frames[1], PlivoHangupRequestedFrame)


@pytest.mark.asyncio
@pytest.mark.parametrize("transcript", [
    "Goodbye, I have to go now.", "Thank you. Take care.", "Alvida", "\u0905\u0932\u0935\u093f\u0926\u093e",
])
async def test_groq_llm_end_call_is_model_selected_and_emits_closing_then_hangup_marker(transcript):
    arguments = '{"reason":"caller is finished","closing_text":"Dhanyavaad, aapse baat karke achha laga."}'

    class ToolStream:
        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(
                        index=0,
                        id="tool-end-1",
                        function=SimpleNamespace(name="end_call", arguments=arguments),
                    )],
                ))])
            return generate()

        async def close(self):
            return None

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=ToolStream()))),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="end-call", client=client)
    llm._messages.append({"role": "user", "content": transcript})
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert isinstance(frames[0], TTSSpeakFrame)
    assert frames[0].text == "Dhanyavaad, aapse baat karke achha laga."
    assert isinstance(frames[1], PlivoHangupRequestedFrame)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transcript",
    ["Amen.", "uh", "yes", "noise", "I don't want to end the call", "Please don't say goodbye"],
)
async def test_groq_ambiguous_short_transcript_does_not_honor_end_call_tool(transcript):
    llm = GroqStreamingLLMProcessor(call_id="ambiguous-end-call", client=object())
    llm._messages.append({"role": "user", "content": transcript})
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool(
        {
            0: {
                "id": "tool-end-ambiguous",
                "function": {
                    "name": "end_call",
                    "arguments": json.dumps({
                        "reason": "caller is finished",
                        "closing_text": "Thank you. Goodbye.",
                    }),
                },
            }
        },
        FrameDirection.DOWNSTREAM,
    )

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert len(frames) == 1 and isinstance(frames[0], TTSSpeakFrame)
    assert frames[0].text.strip().endswith("?")
    assert not any(isinstance(frame, PlivoHangupRequestedFrame) for frame in frames)
    assert llm._messages[-1] == {"role": "assistant", "content": frames[0].text}


@pytest.mark.asyncio
async def test_invalid_end_call_closing_keeps_tool_history_well_formed():
    llm = GroqStreamingLLMProcessor(call_id="invalid-end-call", client=object())
    llm._messages.append({"role": "user", "content": "I need to go now."})
    llm.push_frame = AsyncMock()

    await llm._handle_call_tool(
        {
            0: {
                "id": "tool-end-invalid",
                "function": {
                    "name": "end_call",
                    "arguments": '{"reason":"caller is finished"}',
                },
            }
        },
        FrameDirection.DOWNSTREAM,
    )

    assistant_tool_call = next(message for message in llm._messages if message.get("tool_calls"))
    tool_result = next(message for message in llm._messages if message["role"] == "tool")
    assert tool_result["tool_call_id"] == assistant_tool_call["tool_calls"][0]["id"]
    assert llm._messages[-1]["role"] == "assistant"
    assert llm._messages[-1]["content"]
    assert not any(isinstance(call.args[0], PlivoHangupRequestedFrame) for call in llm.push_frame.await_args_list)


def test_history_truncation_never_keeps_orphan_tool_results():
    llm = GroqStreamingLLMProcessor(call_id="trim-tools", client=object())
    llm._MAX_HISTORY_MESSAGES = 4
    llm._messages.extend([
        {"role": "user", "content": "first turn"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "tool-1",
                "type": "function",
                "function": {"name": "schedule_callback", "arguments": "{}"},
            }],
        },
        {"role": "tool", "tool_call_id": "tool-1", "content": '{"scheduled":true}'},
        {"role": "assistant", "content": "Callback confirmed."},
        {"role": "user", "content": "second turn"},
        {"role": "assistant", "content": "How can I help?"},
    ])

    llm._trim_history()

    seen_tool_ids = set()
    for message in llm._messages[1:]:
        if message.get("tool_calls"):
            seen_tool_ids.update(call["id"] for call in message["tool_calls"])
        elif message["role"] == "tool":
            assert message["tool_call_id"] in seen_tool_ids


@pytest.mark.asyncio
async def test_groq_llm_omits_reasoning_parameters_for_non_reasoning_model(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_MODEL", "vendor/non-reasoning-model")
    stream = FakeChatStream(["Hello!"])
    create = AsyncMock(return_value=stream)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="call-plain", client=client)
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    assert "extra_body" not in create.await_args.kwargs


@pytest.mark.asyncio
async def test_groq_llm_api_error_emits_fallback_without_ending_pipeline():
    class NotFoundError(Exception):
        status_code = 404

    create = AsyncMock(side_effect=NotFoundError("retired model"))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="call-error", client=client)
    llm._messages.append({"role": "user", "content": "mujhe pricing batao"})
    llm.push_frame = AsyncMock()
    llm.push_error = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert len(frames) == 1
    assert isinstance(frames[0], TTSSpeakFrame)
    assert "तकनीकी दिक्कत" in frames[0].text
    assert all(not isinstance(frame, EndFrame) for frame in frames)
    llm.push_error.assert_not_awaited()
    assert create.await_args.kwargs["model"] == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_groq_llm_forwards_content_but_never_reasoning_text():
    class ReasoningStream:
        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content="Namaste.", reasoning="private reasoning"),
                )])
            return generate()

        async def close(self):
            return None

    create = AsyncMock(return_value=ReasoningStream())
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="call-reasoning", client=client)
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [{"content": "Namaste is a greeting.", "score": 1.0}], "call_context": {},
    }))
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    speech = [call.args[0].text for call in llm.push_frame.await_args_list if isinstance(call.args[0], TTSSpeakFrame)]
    assert speech == ["Namaste."]
    assert all("private reasoning" not in part for part in speech)


@pytest.mark.asyncio
async def test_groq_llm_interruption_cancels_active_stream():
    entered = asyncio.Event()
    never = asyncio.Event()

    class BlockingStream:
        def __init__(self):
            self.closed = AsyncMock()

        def __aiter__(self):
            async def generate():
                entered.set()
                await never.wait()
                yield SimpleNamespace(choices=[])
            return generate()

        async def close(self):
            await self.closed()

    stream = BlockingStream()
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=stream))
        ),
        close=AsyncMock(),
    )
    llm = GroqStreamingLLMProcessor(call_id="call-1", client=client)
    llm.push_frame = AsyncMock()

    task = asyncio.create_task(llm._stream_response(FrameDirection.DOWNSTREAM))
    await asyncio.wait_for(entered.wait(), timeout=1)
    llm._response_task = task
    await llm.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)

    assert task.done()
    stream.closed.assert_awaited_once()
    assert isinstance(llm.push_frame.await_args.args[0], InterruptionFrame)
