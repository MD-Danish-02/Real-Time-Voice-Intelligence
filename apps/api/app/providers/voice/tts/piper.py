"""CPU Piper voice loading and PCM synthesis helpers."""

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import soxr

from app.core.config import settings
from app.providers.voice.tts.chatterbox import SynthesisMetrics, SynthesisResult

_VOICES: dict[str, Any] = {}
_VOICE_LOCK = threading.RLock()
TELEPHONY_SAMPLE_RATE = 16000


def voice_id_for_language(language: str) -> str:
    normalized = (language or "").strip().lower()
    if normalized in {"hi", "hi-in", "hinglish"}:
        return settings.PIPER_HINDI_VOICE
    return settings.PIPER_ENGLISH_VOICE


def load_voice(voice_id: str):
    """Load a pre-cached voice once per process; never download at runtime."""
    with _VOICE_LOCK:
        if voice_id in _VOICES:
            return _VOICES[voice_id]
        model_path = Path(settings.PIPER_VOICE_DIR) / f"{voice_id}.onnx"
        config_path = Path(f"{model_path}.json")
        if not model_path.is_file() or not config_path.is_file():
            raise FileNotFoundError(f"Piper voice assets are missing for {voice_id}.")
        try:
            from piper import PiperVoice
        except ImportError as exc:
            raise RuntimeError("piper-tts is required for the configured Piper voice.") from exc
        voice = PiperVoice.load(model_path, use_cuda=False)
        _VOICES[voice_id] = voice
        return voice


def register_loaded_voices(voices: dict[str, Any]) -> None:
    """Share lifespan-preloaded voices with non-Plivo local voice sessions."""
    with _VOICE_LOCK:
        for voice_id, voice in voices.items():
            _VOICES[voice_id] = voice


def load_configured_voices() -> dict[str, Any]:
    """Load the two configured Piper models. Call from a worker thread."""
    return {
        "hi": load_voice(settings.PIPER_HINDI_VOICE),
        "en": load_voice(settings.PIPER_ENGLISH_VOICE),
    }


def synthesize_native_pcm(voice, text: str) -> bytes:
    """Collect Piper int16 chunks. Call this CPU-bound function in a thread."""
    from app.voice_pipeline.approved_pronunciation import english_voice_for_text
    if str(getattr(voice.config, "espeak_voice", "")).startswith("en"):
        voice = english_voice_for_text(voice, text)
    return b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(text))


def resample_pcm16(pcm: bytes, source_rate: int, target_rate: int = TELEPHONY_SAMPLE_RATE) -> bytes:
    if not pcm or source_rate <= 0 or target_rate <= 0:
        return b""
    aligned_pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    if not aligned_pcm:
        return b""
    if source_rate == target_rate:
        return aligned_pcm
    samples = np.frombuffer(aligned_pcm, dtype=np.int16)
    converted = soxr.resample(samples, source_rate, target_rate, quality="MQ")
    return np.asarray(converted, dtype=np.int16).tobytes()


class PiperTTSProvider:
    """Compatibility provider for local voice-test sessions; Plivo uses frame streaming."""

    provider_name = "piper"

    async def synthesize(self, *, text: str, voice_id: str = "default", language: str = "hi") -> SynthesisResult:
        if not str(text or "").strip():
            return SynthesisResult(audio_bytes=b"")
        selected_voice = voice_id if voice_id not in ("", "default", None) else voice_id_for_language(language)
        started = time.perf_counter()
        voice = await asyncio.to_thread(load_voice, selected_voice)
        native_pcm = await asyncio.to_thread(synthesize_native_pcm, voice, text)
        pcm = await asyncio.to_thread(
            resample_pcm16, native_pcm, int(voice.config.sample_rate), TELEPHONY_SAMPLE_RATE
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        audio_ms = len(pcm) / (TELEPHONY_SAMPLE_RATE * 2) * 1000
        return SynthesisResult(
            audio_bytes=pcm,
            sample_rate=TELEPHONY_SAMPLE_RATE,
            format="pcm16",
            metrics=SynthesisMetrics(
                time_to_first_audio_ms=elapsed_ms,
                total_latency_ms=elapsed_ms,
                audio_duration_ms=audio_ms,
                real_time_factor=(elapsed_ms / audio_ms) if audio_ms else 0.0,
                samples_per_second=(len(pcm) // 2 / (elapsed_ms / 1000)) if elapsed_ms else 0.0,
                chunk_count=1 if pcm else 0,
            ),
        )

    async def synthesize_stream(self, *, text: str, voice_id: str = "default", language: str = "hi"):
        result = await self.synthesize(text=text, voice_id=voice_id, language=language)
        if result.audio_bytes:
            yield result.audio_bytes
