"""Offline continuity regressions: fake providers only, no DB/Redis/network."""
import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pipecat.frames.frames import (
    EndFrame, InputAudioRawFrame, InterruptionFrame, OutputAudioRawFrame,
    TTSAudioRawFrame, TranscriptionFrame, TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.serializers.plivo import PlivoFrameSerializer

from app.providers.voice import groq_adapters as groq
from app.voice_pipeline.plivo_stream import (
    PiperPipecatTTSService, PlivoAudioPlaybackStateProcessor,
    VoxAIPlivoFrameSerializer, _transcription_language,
)
from app.voice_pipeline.vad import VADEvent

DIRECTION = FrameDirection.DOWNSTREAM


def client_with_chat(create):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())


@pytest.mark.asyncio
async def test_wire_playback_tracks_serialized_audio_not_synthesis_and_clears_on_interrupt():
    state = {"playback_until": 0.0}
    serializer = VoxAIPlivoFrameSerializer(stream_id="stream", call_id="provider", params=PlivoFrameSerializer.InputParams(
        plivo_sample_rate=8000, sample_rate=16000, auto_hang_up=False,
    ))
    await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000))
    serializer.configure_audio_playback_state(state, call_id="call")
    tracker = PlivoAudioPlaybackStateProcessor(state)
    tracker.push_frame = AsyncMock()
    await tracker.process_frame(TTSAudioRawFrame(b"\0\0" * 16000, 16000, 1), DIRECTION)
    assert state["playback_until"] == 0.0  # not sent to Plivo yet
    payloads = []
    for amplitude in (0, 2000, -2000):
        pcm = amplitude.to_bytes(2, "little", signed=True) * 160
        message = json.loads(await serializer.serialize(OutputAudioRawFrame(pcm, 8000, 1)))
        assert message["event"] == "playAudio"
        assert message["media"]["sampleRate"] == 8000
        payloads.append(base64.b64decode(message["media"]["payload"]))
    assert all(len(payload) == 160 for payload in payloads)  # 20ms mono mu-law
    assert len(set(payloads)) == 3  # ordered, distinct PCM frames survive serialization
    assert state["playback_until"] > groq.time.monotonic()
    assert json.loads(await serializer.serialize(InterruptionFrame()))["event"] == "clearAudio"
    assert state["playback_until"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("playing", [True, False])
async def test_barge_in_requires_sustained_voice_and_actual_playback(playing):
    class VAD:
        threshold = 0.5
        count = 0

        def process_chunk(self, _pcm):
            self.count += 1
            return [VADEvent(True, "SPEECH_STARTED" if self.count == 1 else None, 0.9)]

    stt = groq.GroqWhisperSTTProcessor(call_id="barge", client=object(), vad=VAD())
    stt.push_frame = AsyncMock()
    stt.configure_audio_playback_state({"playback_until": groq.time.monotonic() + 10 if playing else 0})
    frame = InputAudioRawFrame(b"\0\0" * 512, 16000, 1)
    for _ in range(12):
        await stt.process_frame(frame, DIRECTION)
    assert not any(isinstance(c.args[0], InterruptionFrame) for c in stt.push_frame.await_args_list)
    await stt.process_frame(frame, DIRECTION)
    await stt.process_frame(frame, DIRECTION)
    assert sum(isinstance(c.args[0], InterruptionFrame) for c in stt.push_frame.await_args_list) == int(playing)


@pytest.mark.asyncio
async def test_noise_does_not_cancel_pending_reply_but_valid_turn_preserves_previous_input():
    llm = groq.GroqStreamingLLMProcessor(call_id="context", client=object())
    llm.push_frame = AsyncMock()
    llm._messages.append({"role": "user", "content": "Please explain your services."})
    pending = asyncio.create_task(asyncio.Event().wait())
    llm._response_task = pending
    try:
        await llm.process_frame(TranscriptionFrame("Sq.", "caller", "now", finalized=True), DIRECTION)
        assert not pending.cancelled() and not pending.done()
        assert llm._messages[-1]["content"] == "Please explain your services."
        llm._stream_response = AsyncMock()
        await llm.process_frame(TranscriptionFrame("What about security assessments?", "caller", "now", finalized=True), DIRECTION)
        await llm._response_task
        assert pending.cancelled()
        assert [m["content"] for m in llm._messages if m["role"] == "user"] == [
            "Please explain your services.", "What about security assessments?",
        ]
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


def test_short_acknowledgement_keeps_language_but_explicit_switch_wins():
    assert _transcription_language("Thank you.", "en", "hi") == "hi"
    assert _transcription_language("Thank you.", "en", "hinglish") == "hi"
    assert _transcription_language("Please speak English.", "en", "hi") == "en"
    assert _transcription_language("Please speak Hindi.", "en", "en") == "hi"


def test_delivered_greeting_is_in_history_and_intro_guidance_survives_history_trim():
    llm = groq.GroqStreamingLLMProcessor(call_id="intro", client=object())
    greeting = "Hello, I'm your representative. Is now a good time?"
    llm.record_initial_greeting(greeting)
    llm.record_initial_greeting(greeting)
    assert sum(m.get("content") == greeting for m in llm._messages) == 1
    llm._messages.extend({"role": "user", "content": f"Requirement {i}"} for i in range(40))
    llm._trim_history()
    prompt = llm._system_prompt("en")
    assert "already" in prompt and "introduction" in prompt
    assert llm._intro_delivered


@pytest.mark.asyncio
@pytest.mark.parametrize("low_confidence", [False, True])
async def test_whisper_confidence_is_logged_and_low_confidence_never_enters_conversation(low_confidence, monkeypatch):
    log = SimpleNamespace(info=Mock(), warning=Mock(), error=Mock())
    monkeypatch.setattr(groq, "logger", log)
    result = SimpleNamespace(text="Thank you.", language="english", segments=[{
        "no_speech_prob": 0.9 if low_confidence else 0.01,
        "avg_logprob": -2.0 if low_confidence else -0.1,
        "compression_ratio": 3.0 if low_confidence else 1.0,
    }])
    create = AsyncMock(return_value=result)
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    stt = groq.GroqWhisperSTTProcessor(call_id="confidence", client=client, vad=object())
    stt.push_frame = AsyncMock()
    await stt._transcribe(b"\x01\0" * 16000, DIRECTION)
    assert create.await_args.kwargs["response_format"] == "verbose_json"
    diagnostic = next(c.kwargs for c in log.info.call_args_list if c.args[0] == "groq_stt_quality")
    assert diagnostic["audio_duration_ms"] == 1000.0
    assert diagnostic["no_speech_prob"] == result.segments[0]["no_speech_prob"]
    assert diagnostic["avg_logprob"] == result.segments[0]["avg_logprob"]
    assert diagnostic["compression_ratio"] == result.segments[0]["compression_ratio"]
    assert "text" not in diagnostic
    frames = [c.args[0] for c in stt.push_frame.await_args_list]
    assert any(isinstance(f, TranscriptionFrame) for f in frames) is not low_confidence
    if low_confidence:
        await stt._transcribe(b"\x01\0" * 16000, DIRECTION)
        assert sum(isinstance(c.args[0], TTSSpeakFrame) for c in stt.push_frame.await_args_list) == 1


def test_streaming_keeps_long_sentences_and_does_not_flush_tiny_acknowledgements():
    llm = groq.GroqStreamingLLMProcessor
    assert llm._speech_chunk_boundary("Sure, ") is None
    opening = "Sure, let me explain how that works, and then we can discuss your needs."
    boundary = llm._speech_chunk_boundary(opening)
    assert opening[:boundary].endswith(",")
    long_sentence = " ".join(["technical explanation"] * 20)
    assert llm._followup_speech_chunk_boundary(long_sentence) is None
    assert llm._followup_speech_chunk_boundary(long_sentence + ". Next.") == len(long_sentence) + 1


@pytest.mark.asyncio
async def test_terminal_call_suppresses_late_timeout_fallback():
    llm = groq.GroqStreamingLLMProcessor(call_id="terminal", client=client_with_chat(AsyncMock(side_effect=TimeoutError())))
    llm._messages.append({"role": "user", "content": "Please tell me more."})
    llm.push_frame = AsyncMock()
    active = AsyncMock(return_value=False)
    llm.configure_call_lifecycle(playback_state={}, call_active_handler=active)
    await llm._stream_response(DIRECTION)
    active.assert_awaited_once()
    assert not any(isinstance(c.args[0], TTSSpeakFrame) for c in llm.push_frame.await_args_list)


@pytest.mark.asyncio
async def test_stream_end_cancels_pending_reply_without_new_speech():
    llm = groq.GroqStreamingLLMProcessor(call_id="ended", client=object())
    llm.push_frame = AsyncMock()
    pending = asyncio.create_task(asyncio.Event().wait())
    llm._response_task = pending
    await llm.process_frame(EndFrame(), DIRECTION)
    assert pending.cancelled()
    await llm.process_frame(TranscriptionFrame("Tell me more.", "caller", "now", finalized=True), DIRECTION)
    assert llm._call_ending and llm._response_task is None
    assert not any(isinstance(c.args[0], TTSSpeakFrame) for c in llm.push_frame.await_args_list)


def test_sdk_retry_budget_is_disabled_so_application_retries_are_the_only_retries(monkeypatch):
    monkeypatch.setattr(groq, "_configured_groq_api_keys", lambda: ["fake-test-key"])
    # Constructor is synchronous; use a plain callable to avoid an unawaited coroutine.
    captured = {}
    monkeypatch.setattr(groq, "AsyncGroq", lambda **kwargs: captured.update(kwargs) or object())
    groq._new_groq_client()
    assert captured["max_retries"] == 0


@pytest.mark.asyncio
async def test_piper_generated_audio_survives_context_completion_race():
    service = PiperPipecatTTSService({"hi": object(), "en": object()}, call_id="audio-race", language="hi")
    service.push_error = AsyncMock()
    service._piper_contexts.add("context")
    service._piper_audio_contexts.add("context")
    await service._record_context_audio_outcome("context", False)
    service.push_error.assert_not_awaited()
    assert "context" not in service._piper_audio_contexts


@pytest.mark.asyncio
async def test_grounded_stream_keeps_all_sentences_after_opening_without_word_splits():
    sentences = [
        "An assessment reviews the existing controls, and identifies the gaps that need attention.",
        "Implementation then addresses those findings through agreed changes to the environment.",
        "Managed services monitor the controls over time and help the team investigate issues.",
        "The scope depends on the organization's requirements and the systems being reviewed.",
    ]
    response = " ".join(sentences)
    assert len(response) > 280

    class Stream:
        def __aiter__(self):
            async def generate():
                for char in response:
                    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=char))])
            return generate()

        async def close(self):
            pass

    llm = groq.GroqStreamingLLMProcessor(call_id="ordered", client=client_with_chat(AsyncMock(return_value=Stream())))
    llm.configure_grounding_provider(AsyncMock(return_value={
        "knowledge": [{"content": response, "score": 1.0}], "call_context": {},
    }))
    llm._messages.append({"role": "user", "content": "Explain your services."})
    llm.push_frame = AsyncMock()
    await llm._stream_response(DIRECTION)
    spoken = [c.args[0].text for c in llm.push_frame.await_args_list if isinstance(c.args[0], TTSSpeakFrame)]
    assert " ".join(spoken) == response
    assert len(spoken) <= len(sentences) + 1  # one opening clause, then whole sentences
    assert all(part.endswith((",", ".")) for part in spoken)
    assert llm._messages[-1]["content"] == response


@pytest.mark.asyncio
async def test_permission_then_acknowledgement_preserves_stage_and_hinglish_language():
    llm = groq.GroqStreamingLLMProcessor(call_id="progression", client=object())
    llm._default_language = "hinglish"
    llm.record_initial_greeting("Hello, may we discuss your requirements?")
    llm._stream_response = AsyncMock()
    llm.push_frame = AsyncMock()
    for text in ("Yes, please continue.", "Thank you."):
        await llm.process_frame(TranscriptionFrame(text, "caller", "now", language="en", finalized=True), DIRECTION)
        await llm._response_task
    # The first full English answer establishes English, rather than the acknowledgement.
    assert llm._turn_language == "en"
    assert llm._messages[1]["content"] == "Hello, may we discuss your requirements?"
    assert llm._messages[2]["content"] == "Yes, please continue."
    assert llm._intro_delivered
    llm._turn_language = "hi"
    await llm.process_frame(TranscriptionFrame("Thank you.", "caller", "now", language="en", finalized=True), DIRECTION)
    await llm._response_task
    assert llm._turn_language == "hi"
