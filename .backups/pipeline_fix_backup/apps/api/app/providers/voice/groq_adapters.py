"""Groq-backed Pipecat processors for Plivo bidirectional audio streams.

Groq Whisper exposes utterance transcription rather than partial streaming
transcripts. This processor ingests Plivo audio frames continuously, uses the
project VAD to delimit a bounded utterance, and then submits that utterance.
The LLM processor streams chat deltas and emits short text chunks to Piper.
"""
import asyncio
import io
import time
import wave
from typing import Optional

from groq import AsyncGroq
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.core.config import settings
from app.core.logging import get_logger
from app.voice_pipeline.plivo_stream import PIPELINE_SAMPLE_RATE
from app.voice_pipeline.vad import SileroVADDetector

logger = get_logger("voice_pipeline.groq_adapters")


def _new_groq_client() -> AsyncGroq:
    if not settings.GROQ_API_KEY.strip():
        raise RuntimeError("GROQ_API_KEY is required for configured Plivo Groq adapters.")
    return AsyncGroq(api_key=settings.GROQ_API_KEY)


def _pcm16_mono_wav(pcm: bytes, sample_rate: int) -> bytes:
    aligned_pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    if not aligned_pcm or sample_rate <= 0:
        raise ValueError("Groq STT requires non-empty PCM16 mono audio and a valid sample rate.")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(aligned_pcm)
    return output.getvalue()


class GroqWhisperSTTProcessor(FrameProcessor):
    """Buffer live 16 kHz PCM frames to VAD turns and emit final transcripts."""

    def __init__(self, *, call_id: str, client=None, vad=None):
        super().__init__(name="plivo-groq-whisper-stt")
        self.call_id = call_id
        self.client = client or _new_groq_client()
        self.vad = vad or SileroVADDetector(
            min_silence_duration_ms=500,
            max_utterance_duration_ms=20000,
        )
        self.model = settings.GROQ_STT_MODEL
        language = settings.STT_LANGUAGE.strip().lower()
        self.language: Optional[str] = language if language not in ("", "auto") else None
        self._utterance_queue: Optional[asyncio.Queue] = None

    async def setup(self, setup) -> None:
        await super().setup(setup)
        self._utterance_queue = asyncio.Queue(maxsize=2)
        self.create_task(
            self._transcription_worker(),
            name=f"groq-stt-{self.call_id}",
        )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return
        if frame.sample_rate != PIPELINE_SAMPLE_RATE or frame.num_channels != 1:
            raise ValueError("Groq streaming STT expects mono 16 kHz PCM input frames.")

        events = await asyncio.to_thread(self.vad.process_chunk, frame.audio)
        for event in events:
            if event.event_type == "SPEECH_STARTED":
                logger.info("groq_stt_speech_started", call_id=self.call_id)
                await self.push_frame(InterruptionFrame(), direction)
            elif event.event_type == "SPEECH_ENDED" and event.speech_buffer:
                if self._utterance_queue is None:
                    raise RuntimeError("Groq STT processor received audio before Pipecat setup.")
                try:
                    self._utterance_queue.put_nowait((event.speech_buffer, direction))
                except asyncio.QueueFull:
                    logger.error("groq_stt_utterance_queue_full", call_id=self.call_id)
                    await self._emit_retry_prompt(direction)

    async def _emit_retry_prompt(self, direction: FrameDirection) -> None:
        """Keep the call alive and ask the caller to repeat after an STT failure."""
        if self.language == "hi":
            text = "माफ़ कीजिए, आवाज़ साफ़ नहीं आई। कृपया फिर से कहिए।"
        elif self.language == "en":
            text = "Sorry, I couldn't hear that clearly. Could you please say it again?"
        else:
            text = "Maaf kijiye, awaaz clear nahi aayi. Could you please say that again?"
        await self.push_frame(TTSSpeakFrame(text), direction)

    async def _transcription_worker(self) -> None:
        assert self._utterance_queue is not None
        while True:
            pcm, direction = await self._utterance_queue.get()
            try:
                await self._transcribe(pcm, direction)
            finally:
                self._utterance_queue.task_done()

    async def _transcribe(self, pcm: bytes, direction: FrameDirection) -> None:
        started_at = time.perf_counter()
        try:
            wav_bytes = _pcm16_mono_wav(pcm, PIPELINE_SAMPLE_RATE)
            logger.info(
                "groq_stt_request_started",
                call_id=self.call_id,
                model=self.model,
                audio_bytes=len(pcm),
                sample_rate=PIPELINE_SAMPLE_RATE,
            )
            request = {
                "file": ("utterance.wav", wav_bytes, "audio/wav"),
                "model": self.model,
                "response_format": "json",
                "temperature": 0.0,
            }
            if self.language:
                request["language"] = self.language
            result = await self.client.audio.transcriptions.create(**request)
            text = (getattr(result, "text", "") or "").strip()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "groq_stt_request_failed",
                call_id=self.call_id,
                error_type=type(exc).__name__,
            )
            await self._emit_retry_prompt(direction)
            return

        elapsed_ms = round((time.perf_counter() - started_at) * 1000, 1)
        logger.info(
            "groq_stt_request_completed",
            call_id=self.call_id,
            transcript_chars=len(text),
            elapsed_ms=elapsed_ms,
        )
        if text:
            await self.push_frame(
                TranscriptionFrame(
                    text=text,
                    user_id=self.call_id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    language=getattr(result, "language", None),
                    finalized=True,
                ),
                direction,
            )
        else:
            logger.warning("groq_stt_empty_transcription", call_id=self.call_id)
            await self._emit_retry_prompt(direction)

    async def cleanup(self) -> None:
        try:
            await super().cleanup()
        finally:
            await self.client.close()


class GroqStreamingLLMProcessor(FrameProcessor):
    """Stream Groq chat deltas as sequential text frames for the Piper service."""

    _MAX_HISTORY_MESSAGES = 13
    _GPT_OSS_REASONING_MODELS = {"openai/gpt-oss-120b", "openai/gpt-oss-20b"}

    def __init__(self, *, call_id: str, client=None):
        super().__init__(name="plivo-groq-llm")
        self.call_id = call_id
        self.client = client or _new_groq_client()
        self.model = settings.GROQ_MODEL
        language = settings.PIPER_DEFAULT_LANG.strip().lower()
        self._messages = [{
            "role": "system",
            "content": (
                "You are Riya, a warm, professional voice assistant. Keep spoken replies concise, "
                "natural, and relevant; never call the caller 'sir'. Match the caller's language, "
                "including natural Hindi-English code-switching. Do not invent facts, prices, dates, "
                "or commitments. Ask one concise clarification when needed. "
                f"The default voice language is {language}; follow the caller's language when clear."
            ),
        }]
        self._response_task: Optional[asyncio.Task] = None

    def _fallback_response(self) -> str:
        user_text = next(
            (message["content"] for message in reversed(self._messages) if message["role"] == "user"),
            "",
        )
        if any(0x0900 <= ord(char) <= 0x097F for char in user_text):
            return "माफ़ कीजिए, अभी जवाब देने में समस्या हुई। क्या आप फिर से कहेंगे?"
        lowered = f" {user_text.lower()} "
        if any(token in lowered for token in (" haan ", " kya ", " mujhe ", " batao ", " hai ")):
            return "Maaf kijiye, abhi jawab dene mein dikkat hui. Kya aap phir se kahenge?"
        return "I'm sorry, I couldn't respond just now. Could you please say that again?"

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            await self._cancel_response()
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TranscriptionFrame):
            if frame.finalized and frame.text.strip():
                await self._cancel_response()
                self._messages.append({"role": "user", "content": frame.text.strip()})
                self._trim_history()
                self._response_task = asyncio.create_task(
                    self._stream_response(direction),
                    name=f"groq-llm-{self.call_id}",
                )
            return
        await self.push_frame(frame, direction)

    def _trim_history(self) -> None:
        if len(self._messages) > self._MAX_HISTORY_MESSAGES + 1:
            self._messages = [self._messages[0], *self._messages[-self._MAX_HISTORY_MESSAGES :]]

    async def _stream_response(self, direction: FrameDirection) -> None:
        started_at = time.perf_counter()
        first_token_at = None
        response_parts: list[str] = []
        pending = ""
        stream = None
        try:
            request = dict(
                model=self.model,
                messages=list(self._messages),
                stream=True,
                temperature=0.4,
                max_tokens=400,
            )
            if self.model in self._GPT_OSS_REASONING_MODELS:
                # Groq's installed OpenAI-compatible SDK transports unsupported
                # provider fields through extra_body.
                request["extra_body"] = {"reasoning_effort": "low"}
            stream = await self.client.chat.completions.create(**request)
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                text = getattr(delta, "content", None)
                if not text:
                    continue
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                    logger.info(
                        "groq_llm_first_token",
                        call_id=self.call_id,
                        elapsed_ms=round((first_token_at - started_at) * 1000, 1),
                    )
                response_parts.append(text)
                pending += text
                while True:
                    cut = self._speech_chunk_boundary(pending)
                    if cut is None:
                        break
                    speech, pending = pending[:cut].strip(), pending[cut:].lstrip()
                    if speech:
                        await self.push_frame(TTSSpeakFrame(speech), direction)
            if pending.strip():
                await self.push_frame(TTSSpeakFrame(pending.strip()), direction)
            response = "".join(response_parts).strip()
            if response:
                self._messages.append({"role": "assistant", "content": response})
                self._trim_history()
            logger.info(
                "groq_llm_response_completed",
                call_id=self.call_id,
                response_chars=len(response),
                elapsed_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
        except asyncio.CancelledError:
            logger.info("groq_llm_response_cancelled", call_id=self.call_id)
            raise
        except Exception as exc:
            logger.error(
                "groq_llm_response_failed",
                call_id=self.call_id,
                model=self.model,
                http_status=getattr(exc, "status_code", None),
                error_type=type(exc).__name__,
            )
            fallback = self._fallback_response()
            await self.push_frame(TTSSpeakFrame(fallback), direction)
        finally:
            if stream is not None:
                close = getattr(stream, "close", None)
                if close:
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
            if self._response_task is asyncio.current_task():
                self._response_task = None

    @staticmethod
    def _speech_chunk_boundary(text: str) -> Optional[int]:
        """Prefer sentence punctuation; otherwise flush a bounded phrase at a word edge."""
        punctuation = max(text.rfind(mark) for mark in (".", "?", "!", "।", ";", ","))
        if punctuation >= 0:
            return punctuation + 1
        if len(text) >= 56:
            boundary = text.rfind(" ", 40, 56)
            if boundary >= 40:
                return boundary
        return None

    async def _cancel_response(self) -> None:
        task = self._response_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._response_task is task:
            self._response_task = None

    async def cleanup(self) -> None:
        try:
            await self._cancel_response()
            await self.client.close()
        finally:
            await super().cleanup()


def create_groq_stt_processor(*, call_id: str) -> GroqWhisperSTTProcessor:
    """Plivo adapter factory path: app.providers.voice.groq_adapters:create_groq_stt_processor."""
    return GroqWhisperSTTProcessor(call_id=call_id)


def create_groq_llm_processor(*, call_id: str) -> GroqStreamingLLMProcessor:
    """Plivo adapter factory path: app.providers.voice.groq_adapters:create_groq_llm_processor."""
    return GroqStreamingLLMProcessor(call_id=call_id)
