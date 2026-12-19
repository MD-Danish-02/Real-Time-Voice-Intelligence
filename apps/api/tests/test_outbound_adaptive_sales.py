"""Offline sales-flow regressions; official category fixture is evidence, not a runtime answer."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pipecat.frames.frames import TranscriptionFrame, TTSSpeakFrame, InterruptionFrame
from pipecat.processors.frame_processor import FrameDirection
from app.providers.voice.groq_adapters import GroqStreamingLLMProcessor, GroqWhisperSTTProcessor
from app.voice_pipeline.plivo_stream import initial_call_language, _transcription_language, clean_spoken_markdown_and_dashes

CATEGORIES = (
    "Cybersecurity and Cyber Assurance", "ISO and Compliance Implementation",
    "Privacy and Data Protection", "Accessibility and Inclusive Product Engineering",
    "GenAI and Agentic AI Development", "AI Testing and Evaluations",
    "Digital Testing and Automation", "Strategic IT and Architecture Advisory", "Core IT and Managed Services",
)
DIRECTION = FrameDirection.DOWNSTREAM


class Stream:
    def __init__(self, text): self.text = text
    def __aiter__(self):
        async def generate():
            for char in self.text:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=char))])
        return generate()
    async def close(self): pass


def test_english_first_but_acknowledgements_and_requests_are_distinct():
    assert initial_call_language("outbound", "hi") == "en"
    assert initial_call_language("inbound", "hi") == "hi"
    for text in ("Thank you", "Okay", "Hello"):
        assert _transcription_language(text, "en", "hi") == "hi"
    assert _transcription_language("English", "hi", "hi") == "en"
    assert _transcription_language("Please speak Hindi", "en", "en") == "hi"
    assert _transcription_language("Can you explain application testing?", "en", "hi") == "en"


@pytest.mark.parametrize("text", ["1.", "3.", "1. Cybersecurity\n2. Application testing", "Services include 1. Privacy 2. Accessibility"])
def test_spoken_numbers_are_formatting_not_speech(text):
    cleaned = clean_spoken_markdown_and_dashes(text)
    assert "1." not in cleaned and "2." not in cleaned and "3." not in cleaned
    assert clean_spoken_markdown_and_dashes("ISO 27001 and 9:30 AM") == "ISO 27001 and 9:30 AM"
    assert clean_spoken_markdown_and_dashes("We help with SOC 2.") == "We help with SOC 2."


@pytest.mark.asyncio
async def test_all_nine_grounded_categories_are_spoken_completely_in_order():
    response = "Our services include " + ", ".join(CATEGORIES) + "."
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream(response)))))
    llm = GroqStreamingLLMProcessor(call_id="all-nine", client=client)
    llm._turn_language = "en"
    llm._messages.append({"role": "user", "content": "Explain all your services."})
    llm.configure_grounding_provider(AsyncMock(return_value={"knowledge": [{"content": response, "score": 1.0}], "call_context": {}}))
    llm.push_frame = AsyncMock()
    await llm._stream_response(DIRECTION)
    spoken = " ".join(c.args[0].text for c in llm.push_frame.await_args_list if isinstance(c.args[0], TTSSpeakFrame))
    assert spoken == response
    assert all(name in spoken for name in CATEGORIES)
    assert [spoken.index(name) for name in CATEGORIES] == sorted(spoken.index(name) for name in CATEGORIES)
    assert "calculator" not in spoken.lower() and "knowledge hub" not in spoken.lower()
    assert client.chat.completions.create.await_count == 1


@pytest.mark.asyncio
async def test_rate_limit_circuit_avoids_repeat_requests_and_repeat_retrieval():
    class RateLimitError(Exception): status_code = 429
    create = AsyncMock(side_effect=RateLimitError())
    llm = GroqStreamingLLMProcessor(call_id="cooldown", client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    llm._messages.append({"role": "user", "content": "Explain application testing."})
    retrieve = AsyncMock(return_value={"knowledge": [], "call_context": {}})
    llm.configure_grounding_provider(retrieve)
    llm.push_frame = AsyncMock()
    await llm._stream_response(DIRECTION)
    waiting = asyncio.create_task(llm._stream_response(DIRECTION))
    await asyncio.sleep(0.01)
    assert not waiting.done()
    create.assert_awaited_once()
    retrieve.assert_awaited_once()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_successful_closing_blocks_late_transcripts_and_provider_work():
    llm = GroqStreamingLLMProcessor(call_id="closing", client=object())
    llm._messages.append({"role": "user", "content": "Goodbye, I have to go now."})
    llm.push_frame = AsyncMock()
    await llm._handle_call_tool({0: {"id": "end", "function": {"name": "end_call", "arguments": '{"reason":"caller goodbye","closing_text":"Thank you. Goodbye."}'}}}, DIRECTION)
    assert llm._call_ending
    assert llm._playback_state["closing"]
    history = list(llm._messages)
    await llm.process_frame(TranscriptionFrame("Hello", "caller", "now", finalized=True), DIRECTION)
    assert llm._messages == history and llm._response_task is None


def test_concise_policy_cannot_delete_requested_service_sentences():
    response = ". ".join(CATEGORIES) + "."
    assert GroqStreamingLLMProcessor._concise_spoken_summary(response) == response


def test_outbound_stt_remains_bilingual_without_changing_global_config():
    stt = GroqWhisperSTTProcessor(call_id="adaptive", client=object(), vad=object())
    stt.configure_adaptive_language()
    assert stt.language is None and stt._call_default_language == "en"


@pytest.mark.asyncio
async def test_closing_call_cannot_emit_a_late_stt_failure_prompt():
    stt = GroqWhisperSTTProcessor(call_id="late-stt", client=object(), vad=object())
    stt.configure_audio_playback_state({"closing": True})
    stt.push_frame = AsyncMock()
    await stt._emit_retry_prompt(DIRECTION)
    stt.push_frame.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_stt_retry_uses_established_english_not_configured_hindi():
    stt = GroqWhisperSTTProcessor(call_id="english-retry", client=object(), vad=object())
    stt.language = None
    stt.configure_audio_playback_state({"language": "en"})
    stt.push_frame = AsyncMock()
    await stt._emit_retry_prompt(DIRECTION)
    assert "couldn't hear" in stt.push_frame.await_args.args[0].text


@pytest.mark.asyncio
async def test_valid_customer_turn_clears_queued_stale_speech_before_new_reply():
    llm = GroqStreamingLLMProcessor(call_id="stale-audio", client=object())
    llm.configure_call_lifecycle(playback_state={"playback_until": 0})
    llm._stream_response = AsyncMock()
    llm.push_frame = AsyncMock()
    await llm.process_frame(TranscriptionFrame("Please explain application testing.", "caller", "now", finalized=True), DIRECTION)
    await llm._response_task
    assert isinstance(llm.push_frame.await_args_list[0].args[0], InterruptionFrame)
    assert llm._messages[-1]["content"] == "Please explain application testing."
