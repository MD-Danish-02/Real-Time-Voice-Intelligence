import asyncio
import io
import wave
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.core.config import Settings
from app.providers.voice.groq_adapters import (
    GroqStreamingLLMProcessor,
    GroqWhisperSTTProcessor,
)
from app.providers.voice import groq_adapters
from app.voice_pipeline.vad import VADEvent
from app.voice_pipeline import vad as vad_module
from app.voice_pipeline.plivo_stream import PlivoHangupRequestedFrame


def test_groq_llm_model_default_and_override(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    assert Settings(_env_file=None).GROQ_MODEL == "openai/gpt-oss-120b"
    assert Settings(_env_file=None, GROQ_MODEL="openai/gpt-oss-20b").GROQ_MODEL == "openai/gpt-oss-20b"


@pytest.mark.asyncio
async def test_groq_llm_processor_uses_configured_model(monkeypatch):
    monkeypatch.setattr(groq_adapters.settings, "GROQ_MODEL", "openai/gpt-oss-20b")
    client = SimpleNamespace(close=AsyncMock())

    processor = GroqStreamingLLMProcessor(call_id="call-1", client=client)
    try:
        assert processor.model == "openai/gpt-oss-20b"
    finally:
        await processor.cleanup()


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
    assert any(isinstance(frame, InterruptionFrame) for frame in pushed)
    transcript = next(frame for frame in pushed if isinstance(frame, TranscriptionFrame))
    assert transcript.text == "Namaste, Riya."
    assert transcript.finalized is True
    stt.client.close.assert_not_awaited()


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
        assert sum(isinstance(frame, InterruptionFrame) for frame in stt_frames) == 2
    finally:
        transcription_worker.cancel()
        await asyncio.gather(transcription_worker, return_exceptions=True)
        await stt_client.close()
        await llm_client.close()


@pytest.mark.asyncio
async def test_groq_stt_api_failure_emits_retry_prompt_without_ending_call():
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
    assert "say that again" in emitted[0].text
    assert not any(isinstance(frame, EndFrame) for frame in emitted)
    stt.push_error.assert_not_awaited()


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
    assert [frame.text for frame in pushed] == ["Namaste!", "Main Riya hoon."]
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
        "schedule_callback", "end_call"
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
async def test_groq_llm_end_call_is_model_selected_and_emits_closing_then_hangup_marker():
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
    llm.push_frame = AsyncMock()

    await llm._stream_response(FrameDirection.DOWNSTREAM)

    frames = [call.args[0] for call in llm.push_frame.await_args_list]
    assert isinstance(frames[0], TTSSpeakFrame)
    assert frames[0].text == "Dhanyavaad, aapse baat karke achha laga."
    assert isinstance(frames[1], PlivoHangupRequestedFrame)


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
