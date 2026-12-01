"""Provider-independent Plivo streaming pipeline built with Pipecat 1.15 APIs.

This migration path intentionally uses mock STT/LLM processors until an
inference arrangement is separately approved. Piper is the configured TTS.
"""
import asyncio
import importlib
import json
import math
import re
import struct
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    TTSStoppedFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.serializers.plivo import PlivoFrameSerializer
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("voice_pipeline.plivo_stream")

PIPELINE_SAMPLE_RATE = 16000
PLIVO_SAMPLE_RATE = 8000
MAX_MOCK_UTTERANCE_BYTES = PIPELINE_SAMPLE_RATE * 2 * 30
_GREETING_AUDIO_CACHE: dict[tuple[str, str, str, int], bytes] = {}
_GREETING_CACHE_LOCK = asyncio.Lock()
_ROMAN_HINDI_WORDS = {
    "haan", "hai", "hain", "kya", "mujhe", "aap", "nahi", "batao", "bataiye",
    "main", "mera", "meri", "kaise", "boliye", "bolo", "chahiye", "mein", "me",
    "karo", "karna", "raha", "rahi", "hoon", "accha", "acha", "theek", "abhi", "baat",
}
_LANGUAGE_SWITCH_ACTIONS = {
    "speak", "talk", "reply", "respond", "continue", "switch", "use", "say", "back",
    "please", "in", "mein", "me", "bol", "boliye", "bolo", "baat", "jawab", "karo",
}
_ROMAN_HINDI_TO_DEVANAGARI = {
    "namaste": "\u0928\u092e\u0938\u094d\u0924\u0947", "namaskar": "\u0928\u092e\u0938\u094d\u0915\u093e\u0930",
    "main": "\u092e\u0948\u0902", "mai": "\u092e\u0948\u0902", "bol": "\u092c\u094b\u0932",
    "bolti": "\u092c\u094b\u0932\u0924\u0940", "bolta": "\u092c\u094b\u0932\u0924\u093e", "boliye": "\u092c\u094b\u0932\u093f\u090f",
    "rahi": "\u0930\u0939\u0940", "raha": "\u0930\u0939\u093e", "hoon": "\u0939\u0942\u0901", "hun": "\u0939\u0942\u0901",
    "kya": "\u0915\u094d\u092f\u093e", "aap": "\u0906\u092a", "abhi": "\u0905\u092d\u0940", "baat": "\u092c\u093e\u0924",
    "kar": "\u0915\u0930", "karna": "\u0915\u0930\u0928\u093e", "karo": "\u0915\u0930\u094b", "sakte": "\u0938\u0915\u0924\u0947",
    "sakti": "\u0938\u0915\u0924\u0940", "hain": "\u0939\u0948\u0902", "hai": "\u0939\u0948", "ho": "\u0939\u094b",
    "mujhe": "\u092e\u0941\u091d\u0947", "chahiye": "\u091a\u093e\u0939\u093f\u090f", "ke": "\u0915\u0947", "ki": "\u0915\u0940",
    "ka": "\u0915\u093e", "baare": "\u092c\u093e\u0930\u0947", "mein": "\u092e\u0947\u0902", "me": "\u092e\u0947\u0902",
    "batao": "\u092c\u0924\u093e\u0913", "bataiye": "\u092c\u0924\u093e\u0907\u090f", "bataye": "\u092c\u0924\u093e\u0907\u090f",
    "kijiye": "\u0915\u0940\u091c\u093f\u090f", "nahi": "\u0928\u0939\u0940\u0902", "nahin": "\u0928\u0939\u0940\u0902",
    "aur": "\u0914\u0930", "theek": "\u0920\u0940\u0915", "accha": "\u0905\u091a\u094d\u091b\u093e", "acha": "\u0905\u091a\u094d\u091b\u093e",
    "haan": "\u0939\u093e\u0901", "ji": "\u091c\u0940", "shukriya": "\u0936\u0941\u0915\u094d\u0930\u093f\u092f\u093e", "kaise": "\u0915\u0948\u0938\u0947",
    "kyun": "\u0915\u094d\u092f\u094b\u0902", "kahan": "\u0915\u0939\u093e\u0901", "kuch": "\u0915\u0941\u091b", "aaj": "\u0906\u091c",
    "kal": "\u0915\u0932", "aapka": "\u0906\u092a\u0915\u093e", "aapki": "\u0906\u092a\u0915\u0940", "aapke": "\u0906\u092a\u0915\u0947",
    "aapko": "\u0906\u092a\u0915\u094b", "bataungi": "\u092c\u0924\u093e\u090a\u0901\u0917\u0940", "deta": "\u0926\u0947\u0924\u093e",
    "deti": "\u0926\u0947\u0924\u0940", "dete": "\u0926\u0947\u0924\u0947", "milta": "\u092e\u093f\u0932\u0924\u093e",
    "milti": "\u092e\u093f\u0932\u0924\u0940", "samajh": "\u0938\u092e\u091d", "sahayata": "\u0938\u0939\u093e\u092f\u0924\u093e",
    "madad": "\u092e\u0926\u0926", "seva": "\u0938\u0947\u0935\u093e", "minute": "\u092e\u093f\u0928\u091f", "minutes": "\u092e\u093f\u0928\u091f",
    "minit": "\u092e\u093f\u0928\u091f", "vah": "\u0935\u0939", "woh": "\u0935\u094b", "hum": "\u0939\u092e", "ye": "\u092f\u0947",
    "roz": "\u0930\u094b\u091c\u093c", "kaam": "\u0915\u093e\u092e", "badhega": "\u092c\u0922\u093c\u0947\u0917\u093e", "badhegi": "\u092c\u0922\u093c\u0947\u0917\u0940",
}
_TECHNICAL_ABBREVIATIONS = {
    # Keep acronyms as one spoken token. Letter-by-letter spaces encourage
    # Piper/eSpeak to insert an audible pause between every letter.
    "ai": ("\u090f\u0906\u0908", "AI"), "api": ("\u090f\u092a\u0940\u0906\u0908", "API"),
    "crm": ("\u0938\u0940\u0906\u0930\u090f\u092e", "CRM"), "llm": ("\u090f\u0932\u090f\u0932\u090f\u092e", "LLM"),
    "ivr": ("\u0906\u0908\u0935\u0940\u0906\u0930", "IVR"), "sms": ("\u090f\u0938\u090f\u092e\u090f\u0938", "SMS"),
}
_HINDI_DIGITS = {
    "0": "\u0936\u0942\u0928\u094d\u092f", "1": "\u090f\u0915", "2": "\u0926\u094b", "3": "\u0924\u0940\u0928", "4": "\u091a\u093e\u0930",
    "5": "\u092a\u093e\u0901\u091a", "6": "\u091b\u0939", "7": "\u0938\u093e\u0924", "8": "\u0906\u0920", "9": "\u0928\u094c",
}
_DEVANAGARI_DIGITS = str.maketrans("0123456789", "\u0966\u0967\u0968\u0969\u096a\u096b\u096c\u096d\u096e\u096f")
_VOWELS = {
    "aa": ("\u0906", "\u093e"), "ii": ("\u0908", "\u0940"), "ee": ("\u0908", "\u0940"), "uu": ("\u090a", "\u0942"), "oo": ("\u090a", "\u0942"),
    "ai": ("\u0910", "\u0948"), "au": ("\u0914", "\u094c"), "a": ("\u0905", ""), "i": ("\u0907", "\u093f"),
    "e": ("\u090f", "\u0947"), "u": ("\u0909", "\u0941"), "o": ("\u0913", "\u094b"),
}
_CONSONANTS = {
    "kh": "\u0916", "gh": "\u0918", "chh": "\u091b", "ch": "\u091a", "jh": "\u091d", "th": "\u0925", "dh": "\u0927",
    "ph": "\u092b", "bh": "\u092d", "sh": "\u0936", "ng": "\u0919", "ny": "\u091e", "k": "\u0915", "g": "\u0917",
    "c": "\u0915", "j": "\u091c", "t": "\u0924", "d": "\u0926", "n": "\u0928", "p": "\u092a", "b": "\u092c",
    "m": "\u092e", "y": "\u092f", "r": "\u0930", "l": "\u0932", "v": "\u0935", "w": "\u0935", "s": "\u0938",
    "h": "\u0939", "f": "\u092b\u093c", "z": "\u091c\u093c", "q": "\u0915\u093c", "x": "\u0915\u094d\u0938",
}
_HINDI_SUFFIXES = (
    ("enge", "\u0947\u0902\u0917\u0947"), ("ungi", "\u0942\u0901\u0917\u0940"), ("unga", "\u0942\u0901\u0917\u093e"),
    ("aegi", "\u093e\u092f\u0947\u0917\u0940"), ("aega", "\u093e\u092f\u0947\u0917\u093e"), ("egi", "\u0947\u0917\u0940"),
    ("ega", "\u0947\u0917\u093e"), ("oga", "\u094b\u0917\u093e"), ("ogi", "\u094b\u0917\u0940"),
    ("ata", "\u093e\u0924\u093e"), ("ati", "\u093e\u0924\u0940"), ("ete", "\u0947\u0924\u0947"),
    ("te", "\u0924\u0947"),
)
_ENGLISH_PROTECTED_WORDS = {"data", "metadata", "beta", "delta", "agenda", "media", "camera", "customer", "support", "available", "service", "services", "product", "pricing", "meeting", "minute", "minutes", "assistant", "automated", "voice", "english", "cloud", "migration", "platform", "followup", "later"}


def _roman_token_to_devanagari(token: str) -> str:
    value = token.casefold()
    output: list[str] = []
    i = 0
    while i < len(value):
        vowel = next((item for item in sorted(_VOWELS, key=len, reverse=True) if value.startswith(item, i)), None)
        if vowel:
            independent, matra = _VOWELS[vowel]
            output.append(matra if output and output[-1] in _CONSONANTS.values() else independent)
            i += len(vowel)
            continue
        consonant = next((item for item in sorted(_CONSONANTS, key=len, reverse=True) if value.startswith(item, i)), None)
        if consonant:
            output.append(_CONSONANTS[consonant])
            i += len(consonant)
            continue
        return token
    return "".join(output) or token


def _roman_hindi_word(token: str, next_token: str = "") -> str:
    lowered = re.sub(r"([aeiou])\1{2,}", r"\1", token.casefold())
    if lowered == "do" and next_token.casefold() not in {"minute", "minutes", "minit"}:
        return token
    if lowered in _ROMAN_HINDI_TO_DEVANAGARI:
        return _ROMAN_HINDI_TO_DEVANAGARI[lowered]
    if lowered in _ENGLISH_PROTECTED_WORDS:
        return token
    for suffix, devanagari_suffix in _HINDI_SUFFIXES:
        if lowered.endswith(suffix) and len(lowered) > len(suffix) + 1:
            return _roman_token_to_devanagari(lowered[:-len(suffix)]) + devanagari_suffix
    return token


def normalize_piper_speech_text(text: str, language: str) -> str:
    """Normalize Piper-only speech text; the canonical transcript is untouched."""
    spoken = str(text or "").strip()
    if not spoken:
        return ""
    language_key = (language or "").lower()
    hindi = language_key.startswith("hi") or language_key == "hinglish"
    for abbreviation, (hindi_form, english_form) in _TECHNICAL_ABBREVIATIONS.items():
        spoken = re.sub(rf"\b{abbreviation}\b", hindi_form if hindi else english_form, spoken, flags=re.IGNORECASE)
    if hindi:
        spoken = re.sub(r"\bdo(?=\s+min(?:ute|utes|it)\b)", "\u0926\u094b", spoken, flags=re.IGNORECASE)
        matches = list(re.finditer(r"[A-Za-z]+", spoken))
        for index in reversed(range(len(matches))):
            match = matches[index]
            following = matches[index + 1].group(0) if index + 1 < len(matches) else ""
            spoken = spoken[:match.start()] + _roman_hindi_word(match.group(0), following) + spoken[match.end():]
        spoken = re.sub(r"\u20b9\s*([\d,]+)", lambda m: f"{m.group(1)} \u0930\u0941\u092a\u092f\u0947", spoken)
        spoken = re.sub(r"\bINR\s*([\d,]+)", lambda m: f"{m.group(1)} \u0930\u0941\u092a\u092f\u0947", spoken, flags=re.IGNORECASE)
        spoken = re.sub(r"\b(\d{1,2}):(\d{2})\s*(AM|PM)?\b", _normalize_hindi_time, spoken, flags=re.IGNORECASE)
        spoken = spoken.replace("%", " \u092a\u094d\u0930\u0924\u093f\u0936\u0924")
        spoken = re.sub(r"(?<!\w)(\+?\d[\d .()-]{8,}\d)(?!\w)", lambda m: " ".join(_HINDI_DIGITS[d] for d in re.sub(r"\D", "", m.group(1))) if len(re.sub(r"\D", "", m.group(1))) >= 10 else m.group(1), spoken)
        spoken = re.sub(r"\d+", lambda m: m.group(0).translate(_DEVANAGARI_DIGITS), spoken)
    else:
        spoken = re.sub(r"\u20b9\s*([\d,]+)", lambda m: f"{m.group(1)} rupees", spoken)
        spoken = re.sub(r"\bINR\s*([\d,]+)", lambda m: f"{m.group(1)} rupees", spoken, flags=re.IGNORECASE)
        spoken = spoken.replace("%", " percent")
    # Preserve the model's natural word boundaries while removing formatting
    # artifacts that can become artificial pauses in speech.
    spoken = re.sub(r"\s+([,.;:!?])", r"\1", spoken)
    return re.sub(r"\s+", " ", spoken).strip()


def _normalize_hindi_time(match: re.Match) -> str:
    hour, minute, meridiem = match.groups()
    suffix = " \u0938\u0941\u092c\u0939" if (meridiem or "").upper() == "AM" else " \u0936\u093e\u092e" if (meridiem or "").upper() == "PM" else ""
    return f"{hour} \u092c\u091c\u0915\u0930 {minute} \u092e\u093f\u0928\u091f{suffix}"

def _transcription_language(
    text: str, raw_language: str, current_language: Optional[str] = None,
) -> Optional[str]:
    """Resolve a per-utterance language, prioritizing explicit switch intent and script."""
    lowered = (text or "").lower()
    words = set(re.findall(r"[a-z]+", lowered))
    targets = words.intersection({"english", "hindi", "hinglish"})
    actions = words.intersection(_LANGUAGE_SWITCH_ACTIONS)

    # A user may request English while speaking in Devanagari or Hinglish. Honor
    # that explicit preference before falling back to the transcript's script.
    devanagari_switch = bool(
        targets.intersection({"english"})
        and re.search(r"(?:\u092e\u0947\u0902|\u092c\u094b\u0932|\u092c\u093e\u0924|\u091c\u0935\u093e\u092c|\u091c\u093e\u0930\u0940|\u092c\u0926\u0932)", lowered)
    )
    if targets and (actions or devanagari_switch):
        target = next(word for word in reversed(re.findall(r"[a-z]+", lowered)) if word in targets)
        return "en" if target == "english" else "hi"

    if re.search(r"(?:अंग्रेज़ी|अंग्रेजी).{0,24}(?:बोल|बात|जवाब|जारी)|(?:बोल|बात|जवाब|जारी).{0,24}(?:अंग्रेज़ी|अंग्रेजी)", text or ""):
        return "en"
    if re.search(r"(?:हिंदी|हिन्दी|हिंग्लिश).{0,24}(?:बोल|बात|जवाब|जारी)|(?:बोल|बात|जवाब|जारी).{0,24}(?:हिंदी|हिन्दी|हिंग्लिश)", text or ""):
        return "hi"

    if any("\u0900" <= char <= "\u097f" for char in text or ""):
        return "hi"

    # Whisper can label Romanized Hinglish as English. Override that label when
    # the actual utterance contains enough common Hindi conversational words.
    roman_hindi_words = words.intersection(_ROMAN_HINDI_WORDS)
    distinctive_hindi_words = {
        "haan", "hain", "kya", "mujhe", "aap", "nahi", "batao", "bataiye", "boliye",
        "bolo", "chahiye", "mein", "raha", "rahi", "hoon",
    }
    if len(roman_hindi_words) >= 2 or len(roman_hindi_words.intersection(distinctive_hindi_words)) >= 2:
        return "hi"

    normalized_language = (raw_language or "").strip().lower()
    meaningful_word_count = len([word for word in words if len(word) > 1])
    if normalized_language.startswith("hi") or normalized_language in {"hindi", "hinglish"}:
        if current_language == "en" and meaningful_word_count < 3:
            return current_language
        return "hi"
    if normalized_language.startswith("en") or normalized_language == "english":
        if current_language == "hi" and meaningful_word_count < 3:
            return current_language
        return "en"
    if meaningful_word_count >= 3:
        # With no provider language label, ordinary Latin-script text without
        # Roman-Hindi markers is the best available English signal.
        return "en"
    return None


@dataclass
class PlivoHangupRequestedFrame(Frame):
    """Ordered marker that requests hangup after the preceding TTS turn finishes."""

    reason: str = "conversation_complete"


class PlivoCallActionProcessor(FrameProcessor):
    """Run provider hangup only after Piper reports the closing speech stopped."""

    def __init__(self, *, call_id: str, hangup_handler=None):
        super().__init__(name="plivo-call-action")
        self.call_id = call_id
        self.hangup_handler = hangup_handler
        self._hangup_after_tts: Optional[str] = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, PlivoHangupRequestedFrame):
            self._hangup_after_tts = frame.reason
            logger.info("plivo_call_hangup_queued_after_tts", call_id=self.call_id)
            return
        if isinstance(frame, TTSStoppedFrame) and self._hangup_after_tts is not None:
            reason = self._hangup_after_tts
            self._hangup_after_tts = None
            await self.push_frame(frame, direction)
            if self.hangup_handler is None:
                logger.error("plivo_call_hangup_handler_unavailable", call_id=self.call_id)
                return
            try:
                await self.hangup_handler(reason)
                logger.info("plivo_call_hangup_requested", call_id=self.call_id)
            except Exception as exc:
                logger.error(
                    "plivo_call_hangup_request_failed",
                    call_id=self.call_id,
                    error_type=type(exc).__name__,
                )
            return
        await self.push_frame(frame, direction)


def _greeting_cache_key(text: str, voice: str, language: str, sample_rate: int) -> tuple[str, str, str, int]:
    return (text, voice, language, sample_rate)


def get_cached_greeting_audio(*, text: str, voice: str, language: str) -> Optional[bytes]:
    return _GREETING_AUDIO_CACHE.get(_greeting_cache_key(text, voice, language, PIPELINE_SAMPLE_RATE))


async def warmup_plivo_greetings(voices: dict[str, Any]) -> dict[str, dict[str, float | int]]:
    """Synthesize and cache both greetings, then validate Plivo μ-law serialization."""
    from app.providers.voice.tts.piper import resample_pcm16, synthesize_native_pcm, voice_id_for_language

    results: dict[str, dict[str, float | int]] = {}
    async with _GREETING_CACHE_LOCK:
        for language, voice_key in (("hi", "hi"), ("en", "en")):
            text = greeting_for_language(language)
            voice_id = voice_id_for_language(language)
            cache_key = _greeting_cache_key(text, voice_id, language, PIPELINE_SAMPLE_RATE)
            if cache_key in _GREETING_AUDIO_CACHE:
                results[language] = {
                    "synthesis_ms": 0.0,
                    "serialization_ms": 0.0,
                    "audio_bytes": len(_GREETING_AUDIO_CACHE[cache_key]),
                }
                continue

            voice = voices.get(voice_key)
            if voice is None:
                raise RuntimeError(f"Preloaded Piper {language} voice is unavailable.")
            synthesis_started = time.perf_counter()
            speech_text = normalize_piper_speech_text(text, language)
            native_pcm = await asyncio.to_thread(synthesize_native_pcm, voice, speech_text)
            pcm = await asyncio.to_thread(resample_pcm16, native_pcm, int(voice.config.sample_rate))
            synthesis_ms = (time.perf_counter() - synthesis_started) * 1000
            if not pcm:
                raise RuntimeError(f"Piper {language} greeting warmup produced no PCM audio.")

            serialization_started = time.perf_counter()
            serializer = PlivoFrameSerializer(
                stream_id="warmup",
                params=PlivoFrameSerializer.InputParams(
                    plivo_sample_rate=PLIVO_SAMPLE_RATE,
                    sample_rate=PIPELINE_SAMPLE_RATE,
                    auto_hang_up=False,
                ),
            )
            await serializer.setup(SimpleNamespace(audio_in_sample_rate=PIPELINE_SAMPLE_RATE))
            serialized = await serializer.serialize(
                TTSAudioRawFrame(
                    audio=pcm[: len(pcm) - len(pcm) % 2],
                    sample_rate=PIPELINE_SAMPLE_RATE,
                    num_channels=1,
                )
            )
            serialization_ms = (time.perf_counter() - serialization_started) * 1000
            if not serialized:
                raise RuntimeError("Plivo μ-law serializer produced no greeting audio during warmup.")
            message = json.loads(serialized)
            if message.get("event") != "playAudio" or not message.get("media", {}).get("payload"):
                raise RuntimeError("Plivo greeting warmup did not produce a playAudio payload.")

            _GREETING_AUDIO_CACHE[cache_key] = pcm
            results[language] = {
                "synthesis_ms": synthesis_ms,
                "serialization_ms": serialization_ms,
                "audio_bytes": len(pcm),
            }
    return results

def validate_mock_inference_configuration() -> None:
    """Validate the protocol-test-only mock mode; never call this for a live stream."""
    if settings.PLIVO_STREAM_USE_HOSTED_STT or settings.PLIVO_STREAM_USE_HOSTED_LLM:
        raise RuntimeError("Hosted stream inference is disabled pending explicit approval.")
    if settings.PLIVO_STREAM_STT_MODE != "mock" or settings.PLIVO_STREAM_LLM_MODE != "mock":
        raise RuntimeError("Plivo stream validation currently supports only mock STT and mock LLM.")


def validate_start_event(
    message: Any, *, expected_provider_call_id: Optional[str] = None
) -> tuple[str, str]:
    """Validate Plivo's first event and optionally bind it to the stored CallUUID."""
    if not isinstance(message, dict) or message.get("event") != "start":
        raise ValueError("First Plivo WebSocket message must be a start event.")
    start = message.get("start")
    if not isinstance(start, dict):
        raise ValueError("Plivo start event has no start metadata.")
    provider_call_id = start.get("callId")
    stream_id = start.get("streamId")
    media_format = start.get("mediaFormat")
    if not isinstance(provider_call_id, str) or not provider_call_id:
        raise ValueError("Plivo start event has no call ID.")
    if expected_provider_call_id is not None and provider_call_id != expected_provider_call_id:
        raise ValueError("Plivo start event call ID does not match the authenticated call mapping.")
    if not isinstance(stream_id, str) or not stream_id:
        raise ValueError("Plivo start event has no stream ID.")
    if not isinstance(media_format, dict):
        raise ValueError("Plivo start event has no media format.")
    encoding = str(media_format.get("encoding", "")).lower()
    try:
        sample_rate = int(media_format.get("sampleRate"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Plivo start event has an invalid sample rate.") from exc
    if encoding not in ("audio/x-mulaw", "audio/x-mulaw;rate=8000") or sample_rate != PLIVO_SAMPLE_RATE:
        raise ValueError("Plivo stream must use 8 kHz μ-law audio.")
    return provider_call_id, stream_id


class VoxAIPlivoFrameSerializer(PlivoFrameSerializer):
    """Use Pipecat's Plivo μ-law conversion and add strict stream lifecycle checks."""

    async def deserialize(self, data: str | bytes) -> Optional[Frame]:
        try:
            message = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            logger.warning("plivo_stream_malformed_event")
            return EndFrame()

        event = message.get("event") if isinstance(message, dict) else None
        if event == "stop":
            if message.get("streamId") != self._stream_id:
                logger.warning("plivo_stream_stop_id_mismatch", call_id=self._call_id)
                return None
            logger.info(
                "plivo_stream_stop_received",
                call_id=self._call_id,
                stream_id=self._stream_id,
            )
            return EndFrame()
        if event == "start":
            start = message.get("start")
            if not isinstance(start, dict):
                logger.warning("plivo_stream_malformed_start_event", call_id=self._call_id)
                return None
            if (
                start.get("streamId") != self._stream_id
                or start.get("callId") != self._call_id
            ):
                logger.warning("plivo_stream_start_id_mismatch", call_id=self._call_id)
                return None
            # The route consumes and validates the initial start before creating
            # this serializer. A repeated matching start is a protocol error.
            logger.warning("plivo_stream_duplicate_start", call_id=self._call_id)
            return EndFrame()
        if event == "media":
            message_stream_id = message.get("streamId")
            if message_stream_id != self._stream_id:
                logger.warning("plivo_stream_media_id_mismatch", call_id=self._call_id)
                return None
            media = message.get("media")
            if not isinstance(media, dict):
                logger.warning("plivo_stream_malformed_media_event", call_id=self._call_id)
                return None
            if media.get("track") not in (None, "inbound"):
                return None
        return await super().deserialize(data)


class MockSTTProcessor(FrameProcessor):
    """Protocol-only mock STT: detects an audio turn but does not transcribe speech."""

    def __init__(self, *, call_id: str, silence_frames: int = 20, rms_threshold: float = 450.0):
        super().__init__(name="plivo-mock-stt")
        self.call_id = call_id
        self.silence_frames = silence_frames
        self.rms_threshold = rms_threshold
        self._audio = bytearray()
        self._pre_roll: deque[bytes] = deque(maxlen=10)
        self._speech_active = False
        self._silence_count = 0
        self._last_interrupt_at = 0.0

    @staticmethod
    def _rms(pcm: bytes) -> float:
        sample_count = len(pcm) // 2
        if sample_count == 0:
            return 0.0
        total = sum(sample * sample for (sample,) in struct.iter_unpack("<h", pcm[:sample_count * 2]))
        return math.sqrt(total / sample_count)

    async def _emit_mock_transcription(self, direction: FrameDirection) -> None:
        pcm = bytes(self._audio)
        self._audio.clear()
        self._speech_active = False
        self._silence_count = 0
        if not pcm:
            return
        logger.info("plivo_mock_stt_turn_completed", call_id=self.call_id, pcm_bytes=len(pcm))
        await self.push_frame(
            TranscriptionFrame(
                text=f"Mock STT received {len(pcm)} bytes of 16 kHz PCM; speech recognition is disabled.",
                user_id=self.call_id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                finalized=True,
            ),
            direction,
        )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return

        pcm = frame.audio[:len(frame.audio) - (len(frame.audio) % 2)]
        voiced = self._rms(pcm) >= self.rms_threshold
        if voiced:
            if not self._speech_active:
                self._speech_active = True
                self._silence_count = 0
                for earlier_frame in self._pre_roll:
                    self._audio.extend(earlier_frame)
                self._pre_roll.clear()
                now = time.monotonic()
                if now - self._last_interrupt_at > 0.25:
                    # Pipecat's Plivo serializer turns this into clearAudio; TTSService
                    # cancels the active Piper context on the same interruption frame.
                    await self.push_frame(InterruptionFrame(), direction)
                    self._last_interrupt_at = now
            self._audio.extend(pcm)
            self._silence_count = 0
        elif self._speech_active:
            self._audio.extend(pcm)
            self._silence_count += 1
            if self._silence_count >= self.silence_frames:
                await self._emit_mock_transcription(direction)
                self._pre_roll.clear()
        else:
            self._pre_roll.append(pcm)

        # Keep validation buffers bounded. A long utterance is emitted as ordered
        # bounded segments instead of dropping its leading audio.
        if len(self._audio) >= MAX_MOCK_UTTERANCE_BYTES:
            await self._emit_mock_transcription(direction)


class MockLLMProcessor(FrameProcessor):
    """Protocol-only response generator; it never contacts an inference service."""

    def __init__(self, *, call_id: str):
        super().__init__(name="plivo-mock-llm")
        self.call_id = call_id

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            logger.info("plivo_mock_llm_response_generated", call_id=self.call_id)
            await self.push_frame(
                TTSSpeakFrame(
                    "This is a protocol validation response. Live speech recognition and language model inference are disabled."
                ),
                direction,
            )
            return
        await self.push_frame(frame, direction)


class CallTranscriptCaptureProcessor(FrameProcessor):
    """Capture real STT and assistant text frames for post-call persistence."""

    def __init__(
        self,
        *,
        call_id: str,
        segments: Optional[list[dict[str, Any]]] = None,
        capture_customer: bool = True,
        capture_assistant: bool = True,
    ):
        super().__init__(name="plivo-transcript-capture")
        self.call_id = call_id
        self.started_at = time.monotonic()
        self.segments = segments if segments is not None else []
        self.capture_customer = capture_customer
        self.capture_assistant = capture_assistant

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self.capture_customer and isinstance(frame, TranscriptionFrame) and frame.text.strip():
            self.segments.append({
                "speaker": "customer",
                "text": frame.text.strip(),
                "started_at_ms": int((time.monotonic() - self.started_at) * 1000),
            })
        elif self.capture_assistant and isinstance(frame, TTSSpeakFrame) and getattr(frame, "text", "").strip():
            self.segments.append({
                "speaker": "ai",
                "text": frame.text.strip(),
                "started_at_ms": int((time.monotonic() - self.started_at) * 1000),
            })
        await self.push_frame(frame, direction)


class TranscriptionLanguageState:
    """Per-call language hint shared from STT output to the Piper TTS adapter."""

    def __init__(self):
        self.language: Optional[str] = None


class TranscriptionLanguageRouter(FrameProcessor):
    """Remember each recognized utterance language without changing its frame."""

    def __init__(self, state: TranscriptionLanguageState, *, call_id: str):
        super().__init__(name="plivo-transcription-language-router")
        self.state = state
        self.call_id = call_id

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            raw_language = str(getattr(frame, "language", None) or "").strip().lower()
            detected_language = _transcription_language(frame.text, raw_language, self.state.language)
            if detected_language:
                self.state.language = detected_language
            logger.info(
                "plivo_transcription_language_observed",
                call_id=self.call_id,
                language=self.state.language or "text_detection",
            )
        await self.push_frame(frame, direction)


class StreamAdapterConfigurationError(RuntimeError):
    """Safe, stage-specific error for a missing or invalid live stream adapter."""

    def __init__(self, stage: str, reason: str, error_type: str = "ConfigurationError"):
        self.stage = stage
        self.reason = reason
        self.error_type = error_type
        super().__init__(f"Plivo streaming {stage} adapter {reason} ({error_type}).")


def _load_adapter_factory(adapter_path: str, *, stage: str):
    """Resolve a trusted ``module:factory`` that creates a streaming processor.

    STT factories must return a Pipecat FrameProcessor that consumes inbound
    ``InputAudioRawFrame`` frames and emits finalized ``TranscriptionFrame``
    frames. LLM factories must consume those transcription frames and emit
    ``TTSSpeakFrame`` text (or other supported downstream frames). The normal
    Pipecat pipeline then carries that text to the Piper TTS service.
    """
    if not adapter_path or ":" not in adapter_path:
        raise StreamAdapterConfigurationError(stage, "requires a module:factory path")
    module_name, factory_name = adapter_path.rsplit(":", 1)
    if not module_name or not factory_name or module_name.strip() != module_name or factory_name.strip() != factory_name:
        raise StreamAdapterConfigurationError(stage, "has an invalid module:factory path")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise StreamAdapterConfigurationError(
            stage, "module could not be imported", type(exc).__name__
        ) from exc
    try:
        factory = getattr(module, factory_name)
    except AttributeError as exc:
        raise StreamAdapterConfigurationError(
            stage, "factory was not found", type(exc).__name__
        ) from exc
    if not callable(factory):
        raise StreamAdapterConfigurationError(stage, "factory is not callable", "TypeError")
    return factory


def validate_stream_adapter_configuration() -> None:
    """Fail before dialing unless both explicitly selected processor factories load."""
    if settings.PLIVO_STREAM_STT_MODE != "adapter" or settings.PLIVO_STREAM_LLM_MODE != "adapter":
        raise RuntimeError("Live Plivo calls require configured STT and LLM FrameProcessor adapters.")
    if not settings.PLIVO_STREAM_USE_HOSTED_STT or not settings.PLIVO_STREAM_USE_HOSTED_LLM:
        raise RuntimeError(
            "Configured hosted STT/LLM adapters require PLIVO_STREAM_USE_HOSTED_STT=true "
            "and PLIVO_STREAM_USE_HOSTED_LLM=true."
        )
    _load_adapter_factory(settings.PLIVO_STREAM_STT_ADAPTER, stage="STT")
    _load_adapter_factory(settings.PLIVO_STREAM_LLM_ADAPTER, stage="LLM")


def _configured_processor(adapter_path: str, *, call_id: str, stage: str) -> FrameProcessor:
    """Load and instantiate an explicitly configured Pipecat FrameProcessor factory."""
    factory = _load_adapter_factory(adapter_path, stage=stage)
    try:
        processor = factory(call_id=call_id)
    except Exception as exc:
        raise StreamAdapterConfigurationError(
            stage, "factory initialization failed", type(exc).__name__
        ) from exc
    if not isinstance(processor, FrameProcessor):
        raise StreamAdapterConfigurationError(stage, "must return a Pipecat FrameProcessor", "TypeError")
    return processor


class PiperPipecatTTSService(TTSService):
    """Pipecat TTS adapter over the two CPU-preloaded Piper voices."""

    _ROMAN_HINDI_MARKERS = (
        " haan ", " hai ", " hain ", " kya ", " mujhe ", " aap ", " nahi ",
        " batao ", " bataiye ", " main ", " mera ", " meri ", " kaise ", " boliye ",
        " bolo ", " chahiye ", " mein ", " me ", " raha ", " rahi ", " hoon ",
        " accha ", " acha ", " theek ", " abhi ", " baat ",
    )

    def __init__(
        self,
        voices: dict[str, Any],
        *,
        call_id: str,
        language: str = "hi",
        language_state: Optional[TranscriptionLanguageState] = None,
    ):
        from app.providers.voice.tts.piper import voice_id_for_language

        normalized_language = language.strip().lower() if language else "hi"
        if normalized_language not in ("hi", "en", "hinglish"):
            normalized_language = "hi"
        initial_voice_id = voice_id_for_language(normalized_language)
        super().__init__(
            sample_rate=PIPELINE_SAMPLE_RATE,
            settings=TTSSettings(model=None, voice=initial_voice_id, language=normalized_language),
            push_start_frame=True,
            push_stop_frames=True,
        )
        # Pipecat sets this again from setup, but use the configured fixed rate
        # immediately so direct warmup/tests and early frames never see rate 0.
        self._sample_rate = PIPELINE_SAMPLE_RATE
        if not voices.get("hi") or not voices.get("en"):
            raise ValueError("Both preloaded Piper voices are required for Plivo streaming.")
        self.voices = voices
        self.call_id = call_id
        self.language = normalized_language
        self.language_state = language_state or TranscriptionLanguageState()
        self._initial_greeting_protected_until = 0.0
        self._greeting_interruption_logged = False

    def protect_initial_greeting(self, duration_seconds: float) -> None:
        self._initial_greeting_protected_until = time.monotonic() + max(0.0, duration_seconds)
        self._greeting_interruption_logged = False

    def _voice_key_for_text(self, text: str) -> str:
        if any("\u0900" <= char <= "\u097f" for char in text):
            return "hi"
        lowered = f" {text.lower()} "
        if sum(marker in lowered for marker in self._ROMAN_HINDI_MARKERS) >= 2:
            return "hi"
        language_state = getattr(self, "language_state", None)
        detected_language = getattr(language_state, "language", None)
        if detected_language == "hi":
            return "hi"
        if detected_language == "en":
            return "en"
        return "en"

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, TTSSpeakFrame) and not str(getattr(frame, "text", "") or "").strip():
            logger.info("plivo_piper_empty_tts_text_ignored", call_id=self.call_id)
            return
        if isinstance(frame, InterruptionFrame) and time.monotonic() < self._initial_greeting_protected_until:
            if not self._greeting_interruption_logged:
                logger.info("plivo_piper_greeting_interruption_deferred", call_id=self.call_id)
                self._greeting_interruption_logged = True
            return
        await super().process_frame(frame, direction)

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        from app.providers.voice.tts.piper import voice_id_for_language

        if not str(text or "").strip():
            logger.info("plivo_piper_empty_tts_text_ignored", call_id=self.call_id)
            return
        started_at = time.perf_counter()
        voice_key = self._voice_key_for_text(text)
        language = "hi" if voice_key == "hi" else "en"
        voice_id = voice_id_for_language(language)
        cached = get_cached_greeting_audio(text=text, voice=voice_id, language=language)
        logger.info(
            "plivo_piper_synthesis_started",
            call_id=self.call_id,
            voice_id=voice_id,
            sample_rate=PIPELINE_SAMPLE_RATE,
            cache_hit=bool(cached),
        )
        generated_bytes = 0
        synthesis_status = "completed"
        try:
            if cached:
                # 20 ms frames keep the cached opening prompt incremental on the wire.
                frame_bytes = PIPELINE_SAMPLE_RATE * 2 // 50
                aligned = cached[: len(cached) - len(cached) % 2]
                for offset in range(0, len(aligned), frame_bytes):
                    chunk = aligned[offset : offset + frame_bytes]
                    if chunk:
                        generated_bytes += len(chunk)
                        yield TTSAudioRawFrame(
                            audio=chunk,
                            sample_rate=PIPELINE_SAMPLE_RATE,
                            num_channels=1,
                            context_id=context_id,
                        )
                return

            voice = self.voices[voice_key]
            speech_text = normalize_piper_speech_text(text, language)
            iterator = voice.synthesize(speech_text)

            def next_chunk_or_none():
                try:
                    return next(iterator)
                except StopIteration:
                    return None

            async def audio_chunks():
                while True:
                    chunk = await asyncio.to_thread(next_chunk_or_none)
                    if chunk is None:
                        return
                    pcm = getattr(chunk, "audio_int16_bytes", None)
                    if not isinstance(pcm, (bytes, bytearray, memoryview)):
                        raise TypeError("Piper yielded a chunk without PCM16 audio bytes.")
                    pcm = bytes(pcm)
                    # Piper emits PCM16, so discard only a malformed trailing
                    # half-sample instead of passing odd-sized frames downstream.
                    if len(pcm) % 2:
                        pcm = pcm[:-1]
                    if pcm:
                        yield pcm

            async for frame in self._stream_audio_frames_from_iterator(
                audio_chunks(),
                in_sample_rate=int(voice.config.sample_rate),
                context_id=context_id,
            ):
                if isinstance(frame, TTSAudioRawFrame):
                    generated_bytes += len(frame.audio)
                yield frame
        except asyncio.CancelledError:
            synthesis_status = "cancelled"
            logger.info("plivo_piper_synthesis_cancelled", call_id=self.call_id, generated_pcm_bytes=generated_bytes)
            raise
        except Exception as exc:
            synthesis_status = "failed"
            logger.error(
                "plivo_piper_synthesis_failed",
                call_id=self.call_id,
                voice_id=voice_id,
                error_type=type(exc).__name__,
                exc_info=True,
            )
        finally:
            if generated_bytes == 0 and synthesis_status == "completed":
                synthesis_status = "empty_audio"
                logger.error("plivo_piper_empty_audio", call_id=self.call_id, voice_id=voice_id)
            logger.info(
                "plivo_piper_synthesis_completed",
                call_id=self.call_id,
                voice_id=voice_id,
                status=synthesis_status,
                generated_pcm_bytes=generated_bytes,
                elapsed_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )

def build_plivo_pipeline(
    transport,
    *,
    call_id: str,
    piper_voices: dict[str, Any],
    language: str = "hi",
    agent_name: Optional[str] = None,
    agent_gender: Optional[str] = None,
    company_name: Optional[str] = None,
    stt_processor: Optional[FrameProcessor] = None,
    llm_processor: Optional[FrameProcessor] = None,
    schedule_callback_handler=None,
    hangup_handler=None,
    grounding_provider=None,
):
    """Build the call pipeline from configured adapters; never substitute mock inference."""
    if stt_processor is None or llm_processor is None:
        validate_stream_adapter_configuration()
    elif (
        settings.PLIVO_STREAM_STT_MODE != "adapter"
        or settings.PLIVO_STREAM_LLM_MODE != "adapter"
    ):
        raise RuntimeError("Explicit stream processors require adapter mode.")
    if not isinstance(piper_voices, dict) or not piper_voices.get("hi") or not piper_voices.get("en"):
        raise ValueError("Both preloaded Piper voices are required for Plivo streaming.")
    stt = stt_processor or _configured_processor(
        settings.PLIVO_STREAM_STT_ADAPTER, call_id=call_id, stage="STT"
    )
    llm = llm_processor or _configured_processor(
        settings.PLIVO_STREAM_LLM_ADAPTER, call_id=call_id, stage="LLM"
    )
    if not isinstance(stt, FrameProcessor) or not isinstance(llm, FrameProcessor):
        raise TypeError("Plivo streaming STT and LLM adapters must be Pipecat FrameProcessors.")
    if isinstance(stt, MockSTTProcessor) or isinstance(llm, MockLLMProcessor):
        raise TypeError("Protocol-only mock processors cannot be used for live outbound calls.")
    configure_actions = getattr(llm, "configure_call_actions", None)
    if callable(configure_actions):
        configure_actions(schedule_callback_handler=schedule_callback_handler)
    configure_identity = getattr(llm, "configure_call_identity", None)
    if callable(configure_identity):
        configure_identity(
            agent_name=agent_name or "VoxAI",
            gender=agent_gender or settings.VOICE_AGENT_GENDER,
            company_name=company_name or "your organization",
        )
    configure_grounding = getattr(llm, "configure_grounding_provider", None)
    if not isinstance(llm, MockLLMProcessor):
        if grounding_provider is None or not callable(configure_grounding):
            raise RuntimeError("Live Plivo LLM requires a tenant-scoped knowledge grounding provider.")
        configure_grounding(grounding_provider, default_language=language)
    language_state = TranscriptionLanguageState()
    language_router = TranscriptionLanguageRouter(language_state, call_id=call_id)
    tts = PiperPipecatTTSService(
        piper_voices,
        call_id=call_id,
        language=language,
        language_state=language_state,
    )
    transcript = CallTranscriptCaptureProcessor(call_id=call_id)
    customer_capture = CallTranscriptCaptureProcessor(
        call_id=call_id,
        segments=transcript.segments,
        capture_customer=True,
        capture_assistant=False,
    )
    assistant_capture = CallTranscriptCaptureProcessor(
        call_id=call_id,
        segments=transcript.segments,
        capture_customer=False,
        capture_assistant=True,
    )
    call_actions = PlivoCallActionProcessor(call_id=call_id, hangup_handler=hangup_handler)
    pipeline = Pipeline([
        transport.input(), stt, language_router, customer_capture, llm,
        assistant_capture, tts, call_actions, transport.output()
    ])
    return pipeline, stt, llm, tts, transcript


def greeting_for_language(
    language: str,
    *,
    agent_name: Optional[str] = None,
    company_name: Optional[str] = None,
    spoken_company_name: Optional[str] = None,
    gender: Optional[str] = None,
    lead_name: Optional[str] = None,
) -> str:
    """Build a short, natural tenant-configured opening for a live call."""
    agent_name = (agent_name or "VoxAI").strip()
    company_name = (company_name or "your organization").strip()
    spoken_company = (spoken_company_name or company_name).strip()
    is_feminine = (gender or "female").strip().lower() != "male"
    cleaned_lead_name = ""
    if isinstance(lead_name, str):
        candidate = " ".join(lead_name.split())
        if candidate.casefold() not in {"none", "null"} and not re.match(
            r"^direct\s+dial(?:\b|$)", candidate, flags=re.IGNORECASE
        ) and not re.search(r"<[^>]*>", candidate):
            # Keep caller-facing personalization short and plain. CRM-provided
            # markup/control characters are not useful to speech synthesis.
            candidate = re.sub(r"[^\w\s.'’\-]", "", candidate, flags=re.UNICODE)
            candidate = re.sub(r"\s+", " ", candidate).strip(" .,:;!?'")
            if candidate and any(character.isalnum() for character in candidate):
                cleaned_lead_name = candidate[:80].rstrip()
                if len(candidate) > 80 and " " in cleaned_lead_name:
                    cleaned_lead_name = cleaned_lead_name.rsplit(" ", 1)[0]
    salutation = f" {cleaned_lead_name}" if cleaned_lead_name else ""
    if language == "en":
        return f"Hi{salutation}! This is {agent_name} calling from {company_name}. Is now a good time for a quick conversation?"
    if language == "hinglish":
        verb = "rahi" if is_feminine else "raha"
        return f"Namaste{salutation}! Main {agent_name}, {spoken_company} se bol {verb} hoon. Kya abhi do minute baat karna theek rahega?"
    verb = "रही" if is_feminine else "रहा"
    return f"नमस्ते{salutation}! मैं {agent_name}, {spoken_company} से बोल {verb} हूँ। क्या अभी दो मिनट बात करना ठीक रहेगा?"
