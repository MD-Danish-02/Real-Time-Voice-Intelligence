"""Provider-independent Plivo streaming pipeline built with Pipecat 1.15 APIs.

This migration path intentionally uses mock STT/LLM processors until an
inference arrangement is separately approved. Piper is the configured TTS.
"""
import asyncio
import html
import importlib
import json
import math
import re
import struct
import time
import unicodedata
from datetime import date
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
    "vapt": ("\u0935\u0940 \u090f \u092a\u0940 \u091f\u0940", "V A P T"),
    "gdpr": ("\u091c\u0940 \u0921\u0940 \u092a\u0940 \u0906\u0930", "G D P R"),
    "dpdpa": ("\u0921\u0940 \u092a\u0940 \u0921\u0940 \u092a\u0940 \u090f", "D P D P A"),
    "iso": ("\u0906\u0908 \u090f\u0938 \u0913", "I S O"),
    "vnc": ("\u0935\u0940 \u090f\u0928 \u0938\u0940", "V N C"),
    "ivr": ("\u0906\u0908\u0935\u0940\u0906\u0930", "IVR"), "sms": ("\u090f\u0938\u090f\u092e\u090f\u0938", "SMS"),
    "saas": ("\u0938\u093e\u0938", "SaaS"), "b2b": ("\u092c\u0940 \u091f\u0942 \u092c\u0940", "B2B"),
    "b2c": ("\u092c\u0940 \u091f\u0942 \u0938\u0940", "B2C"), "ui": ("\u092f\u0942\u0906\u0908", "UI"),
    "ux": ("\u092f\u0942\u090f\u0915\u094d\u0938", "UX"), "url": ("\u092f\u0942\u0906\u0930\u090f\u0932", "URL"),
    "otp": ("\u0913\u091f\u0940\u092a\u0940", "OTP"), "sla": ("\u090f\u0938\u090f\u0932\u090f", "SLA"),
    "roi": ("\u0906\u0930\u0913\u0906\u0908", "ROI"), "sdk": ("\u090f\u0938\u0921\u0940\u0915\u0947", "SDK"),
    "pdf": ("\u092a\u0940\u0921\u0940\u090f\u092b", "PDF"), "sql": ("\u090f\u0938\u0915\u094d\u092f\u0942\u090f\u0932", "SQL"),
    "tts": ("\u091f\u0940\u091f\u0940\u090f\u0938", "TTS"), "stt": ("\u090f\u0938\u091f\u0940\u091f\u0940", "STT"),
    "erp": ("\u0908\u0906\u0930\u092a\u0940", "ERP"), "aws": ("\u090f\u0921\u092c\u094d\u0932\u094d\u092f\u0942\u090f\u0938", "AWS"),
    "gcp": ("\u091c\u0940\u0938\u0940\u092a\u0940", "GCP"), "ios": ("\u0906\u0908\u0913\u090f\u0938", "iOS"),
}
_LETTER_NAMES_HI = {
    "a": "\u090f", "b": "\u092c\u0940", "c": "\u0938\u0940", "d": "\u0921\u0940",
    "e": "\u0908", "f": "\u090f\u092b", "g": "\u091c\u0940", "h": "\u090f\u091a",
    "i": "\u0906\u0908", "j": "\u091c\u0947", "k": "\u0915\u0947", "l": "\u090f\u0932",
    "m": "\u090f\u092e", "n": "\u090f\u0928", "o": "\u0913", "p": "\u092a\u0940",
    "q": "\u0915\u094d\u092f\u0942", "r": "\u0906\u0930", "s": "\u090f\u0938", "t": "\u091f\u0940",
    "u": "\u092f\u0942", "v": "\u0935\u0940", "w": "\u0921\u092c\u094d\u0932\u094d\u092f\u0942", "x": "\u090f\u0915\u094d\u0938",
    "y": "\u0935\u093e\u0908", "z": "\u091c\u093c\u0947\u0921",
}
_ENGLISH_LOANWORDS_HI = {
    "service": "\u0938\u0930\u094d\u0935\u093f\u0938", "services": "\u0938\u0930\u094d\u0935\u093f\u0938\u0947\u091c\u093c",
    "platform": "\u092a\u094d\u0932\u0947\u091f\u092b\u093c\u0949\u0930\u094d\u092e", "platforms": "\u092a\u094d\u0932\u0947\u091f\u092b\u093c\u0949\u0930\u094d\u092e\u094d\u0938",
    "voice": "\u0935\u0949\u0907\u0938", "cloud": "\u0915\u094d\u0932\u093e\u0909\u0921",
    "mobile": "\u092e\u094b\u092c\u093e\u0907\u0932", "web": "\u0935\u0947\u092c",
    "website": "\u0935\u0947\u092c\u0938\u093e\u0907\u091f", "analytics": "\u090f\u0928\u093e\u0932\u093f\u091f\u093f\u0915\u094d\u0938",
    "automation": "\u0911\u091f\u094b\u092e\u0947\u0936\u0928", "automated": "\u0911\u091f\u094b\u092e\u0947\u091f\u0947\u0921",
    "assistant": "\u0905\u0938\u093f\u0938\u094d\u091f\u0947\u0902\u091f", "agent": "\u090f\u091c\u0947\u0902\u091f",
    "agents": "\u090f\u091c\u0947\u0902\u091f\u094d\u0938", "pricing": "\u092a\u094d\u0930\u093e\u0907\u0938\u093f\u0902\u0917",
    "price": "\u092a\u094d\u0930\u093e\u0907\u0938", "cost": "\u0915\u0949\u0938\u094d\u091f",
    "plan": "\u092a\u094d\u0932\u093e\u0928", "plans": "\u092a\u094d\u0932\u093e\u0928\u094d\u0938",
    "product": "\u092a\u094d\u0930\u094b\u0921\u0915\u094d\u091f", "products": "\u092a\u094d\u0930\u094b\u0921\u0915\u094d\u091f\u094d\u0938",
    "feature": "\u092b\u093c\u0940\u091a\u0930", "features": "\u092b\u093c\u0940\u091a\u0930\u094d\u0938",
    "support": "\u0938\u092a\u094b\u0930\u094d\u091f", "available": "\u0905\u0935\u0947\u0932\u0947\u092c\u0932",
    "meeting": "\u092e\u0940\u091f\u093f\u0902\u0917", "callback": "\u0915\u0949\u0932\u092c\u0948\u0915",
    "customer": "\u0915\u0938\u094d\u091f\u092e\u0930", "customers": "\u0915\u0938\u094d\u091f\u092e\u0930\u094d\u0938",
    "client": "\u0915\u094d\u0932\u093e\u0907\u0902\u091f", "clients": "\u0915\u094d\u0932\u093e\u0907\u0902\u091f\u094d\u0938",
    "software": "\u0938\u0949\u092b\u093c\u094d\u091f\u0935\u0947\u092f\u0930", "system": "\u0938\u093f\u0938\u094d\u091f\u092e",
    "systems": "\u0938\u093f\u0938\u094d\u091f\u092e\u094d\u0938", "data": "\u0921\u0947\u091f\u093e",
    "metadata": "\u092e\u0947\u091f\u093e\u0921\u0947\u091f\u093e", "digital": "\u0921\u093f\u091c\u093f\u091f\u0932",
    "online": "\u0911\u0928\u0932\u093e\u0907\u0928", "founder": "\u092b\u093c\u093e\u0909\u0902\u0921\u0930",
    "founders": "\u092b\u093c\u093e\u0909\u0902\u0921\u0930\u094d\u0938", "company": "\u0915\u0902\u092a\u0928\u0940",
    "business": "\u092c\u093f\u091c\u093c\u0928\u0947\u0938", "team": "\u091f\u0940\u092e",
    "office": "\u0911\u092b\u093c\u093f\u0938", "email": "\u0908\u092e\u0947\u0932",
    "phone": "\u092b\u093c\u094b\u0928", "call": "\u0915\u0949\u0932",
    "solution": "\u0938\u0949\u0932\u094d\u092f\u0942\u0936\u0928", "solutions": "\u0938\u0949\u0932\u094d\u092f\u0942\u0936\u0902\u0938",
    "integration": "\u0907\u0902\u091f\u0940\u0917\u094d\u0930\u0947\u0936\u0928", "integrations": "\u0907\u0902\u091f\u0940\u0917\u094d\u0930\u0947\u0936\u0902\u0938",
    "workflow": "\u0935\u0930\u094d\u0915\u092b\u093c\u094d\u0932\u094b", "workflows": "\u0935\u0930\u094d\u0915\u092b\u093c\u094d\u0932\u094b\u091c\u093c",
    "dashboard": "\u0921\u0948\u0936\u092c\u094b\u0930\u094d\u0921", "security": "\u0938\u093f\u0915\u094d\u092f\u094b\u0930\u093f\u091f\u0940",
    "compliance": "\u0915\u092e\u094d\u092a\u094d\u0932\u093e\u092f\u0902\u0938", "enterprise": "\u090f\u0902\u091f\u0930\u092a\u094d\u0930\u093e\u0907\u091c\u093c",
    "demo": "\u0921\u0947\u092e\u094b", "account": "\u0905\u0915\u093e\u0909\u0902\u091f",
    "accounts": "\u0905\u0915\u093e\u0909\u0902\u091f\u094d\u0938", "english": "\u0907\u0902\u0917\u094d\u0932\u093f\u0936",
    "hindi": "\u0939\u093f\u0902\u0926\u0940", "hinglish": "\u0939\u093f\u0902\u0917\u094d\u0932\u093f\u0936",
    "realtime": "\u0930\u093f\u092f\u0932\u091f\u093e\u0907\u092e", "followup": "\u092b\u093c\u0949\u0932\u094b\u0905\u092a",
    "later": "\u0932\u0947\u091f\u0930", "update": "\u0905\u092a\u0921\u0947\u091f",
    "updates": "\u0905\u092a\u0921\u0947\u091f\u094d\u0938", "owner": "\u0913\u0928\u0930",
    "management": "\u092e\u0948\u0928\u0947\u091c\u092e\u0947\u0902\u091f", "android": "\u090f\u0902\u0921\u094d\u0930\u0949\u092f\u0921",
    "desktop": "\u0921\u0947\u0938\u094d\u0915\u091f\u0949\u092a", "beta": "\u092c\u0940\u091f\u093e",
    "delta": "\u0921\u0947\u0932\u094d\u091f\u093e", "agenda": "\u090f\u091c\u0947\u0902\u0921\u093e",
    "media": "\u092e\u0940\u0921\u093f\u092f\u093e", "camera": "\u0915\u0948\u092e\u0930\u093e",
    "migration": "\u092e\u093e\u0907\u0917\u094d\u0930\u0947\u0936\u0928",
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


def _deduplicate_spoken_repeats(text: str) -> str:
    """Remove unnatural immediate word and phrase repetitions without touching hyphenated Hindi."""
    if not text:
        return ""
    deduped = text
    # Collapse immediate whitespace-separated repeated words (preserving digits and
    # hyphenated reduplications such as कौन-कौन or धीरे-धीरे).
    word_repeat = re.compile(
        r"(?iu)(?<!\S)([^\s\d,.;:!?।\-\u2010-\u2015]{2,})\s+\1(?=(?:\s|[,.;:!?।]|$))"
    )
    for _ in range(3):
        updated = word_repeat.sub(r"\1", deduped)
        if updated == deduped:
            break
        deduped = updated

    # Drop immediate repeated sentences/clauses or trailing clause stutters
    # (for example, "यह मदद करता है। करता है।" -> "यह मदद करता है।"), only
    # splitting on punctuation followed by whitespace or end-of-string so emails
    # and decimals remain intact.
    segments = re.findall(r"(?:[^.!?;।\n]|[.!?;।](?!\s|$))+(?:[.!?;।]+(?=\s|$)|$)", deduped)
    if len(segments) <= 1:
        return deduped.strip()
    kept: list[str] = []
    prev_words: list[str] = []
    for segment in segments:
        stripped = segment.strip()
        if not stripped:
            continue
        words = [
            token.casefold()
            for token in re.findall(r"[^\s,.;:!?।\"'()\[\]{}]+", stripped, flags=re.UNICODE)
        ]
        if words and prev_words:
            if words == prev_words:
                continue
            if len(words) <= 4 and len(prev_words) > len(words) and prev_words[-len(words) :] == words:
                continue
        kept.append(stripped)
        if words:
            prev_words = words
    return " ".join(kept) if kept else deduped.strip()


def clean_spoken_markdown_and_dashes(text: str) -> str:
    """Strip Markdown/special symbols, deduplicate repeats, and normalize dashes for natural speech."""
    cleaned = repair_mojibake_text(str(text or ""))
    if not cleaned:
        return ""
    # A streamed list marker may arrive alone or at the end of an opening
    # clause. It is formatting, never a spoken sentence or a new TTS chunk.
    source_with_markers = cleaned
    cleaned = re.sub(
        r"(?<!\S)\d{1,2}[.)](?=\s|$)",
        lambda match: match.group(0) if re.search(r"\b[A-Z]{2,}\s+$", source_with_markers[:match.start()]) else "",
        cleaned,
    )
    # Unwrap Markdown links [label](url) -> label.
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    # Parenthetical/bracketed cues are not caller-facing speech. Drop them
    # before transcript capture for spoken output and before Piper synthesis.
    cleaned = re.sub(r"\([^()]*\)|（[^（）]*）|\[[^\[\]]*\]", " ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    # Strip line-leading Markdown headings and bullet/numbered list markers.
    lines = []
    for raw_line in cleaned.splitlines():
        line = re.sub(r"^\s{0,3}(?:#{1,6}\s+|[-*\u2022\u25e6\u25aa\u25c6\u2713\u2714\u2192\u2190]+\s+|\d+[.)]\s+)", "", raw_line)
        line = line.strip()
        if line:
            lines.append(line)
    cleaned = ", ".join(lines) if len(lines) > 1 else (lines[0] if lines else "")
    # Strip paired/stray emphasis and code delimiters.
    cleaned = re.sub(r"(\*\*|__|`+)(.*?)\1", r"\2", cleaned)
    cleaned = re.sub(r"\*([^*]+)\*", r"\1", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "").replace("*", "")
    # Normalize Unicode dashes/hyphens (e.g., U+2011 non-breaking hyphen, en/em dashes)
    # so TTS voices never choke or inject garbled phoneme artifacts.
    cleaned = re.sub(r"\s*[\u2013\u2014\u2015]\s*", ", ", cleaned)
    cleaned = re.sub(r"(?<=\d)[\u2010\u2011\u2012\u2212](?=\d)", "-", cleaned)
    cleaned = re.sub(r"[\u2010\u2011\u2012\u2212]+", " ", cleaned)
    # Protect URLs briefly so colons/slashes inside explicit URLs are not mangled before handling prose punctuation.
    protected_urls: list[tuple[str, str]] = []
    def _protect_url(match):
        marker = f"\ue210{len(protected_urls)}\ue211"
        protected_urls.append((marker, match.group(0)))
        return marker
    cleaned = re.sub(r"https?://\S+", _protect_url, cleaned, flags=re.IGNORECASE)
    # Replace ampersands and unnatural prose colons/slashes while preserving times (10:30, 18:00:00) and dates (12/08/2026).
    has_devanagari = any("\u0900" <= ch <= "\u097f" for ch in cleaned)
    cleaned = re.sub(r"\s*&\s*", " \u0914\u0930 " if has_devanagari else " and ", cleaned)
    cleaned = re.sub(r"(?<!\d):(?!(?:\d|//))", ", ", cleaned)
    cleaned = re.sub(r"(?<!\d)\s*/\s*(?!\d)", " ", cleaned)
    # Remove stray decorative/markup symbols that cause awkward TTS pronunciation.
    cleaned = re.sub(r"[~|\u2022\u25e6\u25aa\u25c6\u2713\u2714\u2605\u2606\u2192\u2190^<>{}\[\]#]+", " ", cleaned)
    cleaned = re.sub(r"\s*,\s*([,.;:!?।])", r"\1", cleaned)
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    for marker, url in protected_urls:
        cleaned = cleaned.replace(marker, url)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _deduplicate_spoken_repeats(cleaned)
    cleaned = re.sub(r"[\s,]+$", "", cleaned) if cleaned.endswith(",") else cleaned
    return re.sub(r"\s+", " ", cleaned).strip()


def _english_word_to_devanagari(token: str) -> str:
    """Transliterate an arbitrary English/Latin word or uppercase acronym into Devanagari phonetics."""
    if not token or not any(ch.isascii() and ch.isalpha() for ch in token):
        return token
    lowered = token.casefold()
    if lowered in _ENGLISH_LOANWORDS_HI:
        return _ENGLISH_LOANWORDS_HI[lowered]
    if token.isupper() and 2 <= len(token) <= 5 and token.isalpha():
        return " ".join(_LETTER_NAMES_HI.get(ch.lower(), ch) for ch in token)
    # Mixed-case brand acronyms (e.g. a run of capitals followed by ordinary
    # letters) are spoken as their letters without maintaining a brand list.
    if (2 <= len(token) <= 6 and re.fullmatch(r"[A-Z]{2,}[a-z]?[A-Z]?", token)
            and token.isalpha()):
        return " ".join(_LETTER_NAMES_HI.get(ch.lower(), ch) for ch in token)
    w = lowered
    replacements = (
        (r"tion$", "shun"), (r"sion$", "zhun"), (r"ment$", "ment"), (r"ness$", "nes"),
        (r"able$", "ebal"), (r"ible$", "ibal"), (r"ing$", "ing"), (r"er$", "ar"),
        (r"or$", "ar"), (r"ight", "ait"),
        (r"^kn", "n"), (r"^wr", "r"), (r"^wh", "v"), (r"qu", "kv"),
        (r"ph", "f"), (r"sh", "S"), (r"ch", "C"), (r"th", "T"), (r"zh", "Z"),
        (r"ng", "Ng"), (r"ck", "k"), (r"dg(?=[eiy])", "j"),
        (r"c(?=[eiy])", "s"), (r"g(?=[eiy])", "j"),
        (r"c", "k"), (r"q", "k"), (r"w", "v"), (r"x", "ks"),
        (r"ee|ea", "I"), (r"oo", "U"), (r"ai|ay", "E"), (r"oa|ow", "O"),
        (r"au|aw", "A"), (r"oi|oy", "Oy"), (r"ou", "au"),
        (r"([bcdfghjklmnpqrstvzSCTZ])\1+", r"\1"),
    )
    for pat, rep in replacements:
        w = re.sub(pat, rep, w)
    if len(w) > 3 and w.endswith("e") and any(v in w[:-1] for v in "aeiouIEUAO"):
        w = w[:-1]
    cons = {
        "k": "\u0915", "g": "\u0917", "C": "\u091a", "j": "\u091c",
        "T": "\u0924", "t": "\u091f", "d": "\u0921", "n": "\u0928",
        "p": "\u092a", "f": "\u092b\u093c", "b": "\u092c", "m": "\u092e",
        "y": "\u092f", "r": "\u0930", "l": "\u0932", "v": "\u0935",
        "S": "\u0936", "s": "\u0938", "h": "\u0939", "z": "\u091c\u093c",
        "Z": "\u091c\u093c",
    }
    vowels = {
        "a": ("\u0905", ""), "e": ("\u090f", "\u0947"), "i": ("\u0907", "\u093f"),
        "o": ("\u0913", "\u094b"), "u": ("\u0909", "\u0941"),
        "I": ("\u0908", "\u0940"), "U": ("\u090a", "\u0942"),
        "E": ("\u090f", "\u0947"), "O": ("\u0913", "\u094b"),
        "A": ("\u0911", "\u0949"), "Oy": ("\u0911\u092f", "\u0949\u092f"),
    }
    out: list[str] = []
    idx = 0
    prev_was_cons = False
    while idx < len(w):
        if w[idx : idx + 2] in vowels:
            ind, matra = vowels[w[idx : idx + 2]]
            out.append(matra if prev_was_cons else ind)
            prev_was_cons = False
            idx += 2
            continue
        ch = w[idx]
        if ch == "N":
            out.append("\u0902")
            prev_was_cons = False
            idx += 1
            continue
        if ch in vowels:
            ind, matra = vowels[ch]
            if ch == "a":
                if not prev_was_cons:
                    out.append("\u0905")
                elif idx == len(w) - 1:
                    out.append("\u093e")
            else:
                out.append(matra if prev_was_cons else ind)
            prev_was_cons = False
            idx += 1
            continue
        if ch in cons:
            if prev_was_cons and idx < len(w) - 1:
                out.append("\u094d")
            out.append(cons[ch])
            prev_was_cons = True
            idx += 1
            continue
        out.append(ch)
        prev_was_cons = False
        idx += 1
    return "".join(out) or token


def _roman_hindi_word(token: str, next_token: str = "", *, phonetic_english: bool = False) -> str:
    lowered = re.sub(r"([aeiou])\1{2,}", r"\1", token.casefold())
    if phonetic_english and lowered in _ENGLISH_LOANWORDS_HI:
        return _ENGLISH_LOANWORDS_HI[lowered]
    if lowered == "do" and next_token.casefold() not in {"minute", "minutes", "minit"}:
        return _english_word_to_devanagari(token) if phonetic_english else token
    if lowered in _ROMAN_HINDI_TO_DEVANAGARI:
        return _ROMAN_HINDI_TO_DEVANAGARI[lowered]
    if lowered in _ENGLISH_PROTECTED_WORDS:
        return _english_word_to_devanagari(token) if phonetic_english else token
    for suffix, devanagari_suffix in _HINDI_SUFFIXES:
        if lowered.endswith(suffix) and len(lowered) > len(suffix) + 1:
            return _roman_token_to_devanagari(lowered[:-len(suffix)]) + devanagari_suffix
    if phonetic_english:
        return _english_word_to_devanagari(token)
    return token


def normalize_piper_speech_text(
    text: str,
    language: str,
    *,
    proper_names: tuple[str, ...] | list[str] = (),
    phonetic_english: bool = False,
) -> str:
    """Normalize Piper-only speech text; the canonical transcript is untouched."""
    language_key = (language or "").lower()
    hindi = language_key.startswith("hi") or language_key == "hinglish"
    pre_cleaned = re.sub(r"\s*&\s*", " \u0914\u0930 " if hindi else " and ", str(text or ""))
    spoken = clean_spoken_markdown_and_dashes(pre_cleaned)
    if not spoken:
        return ""
    if hindi and phonetic_english:
        from app.voice_pipeline.approved_pronunciation import approved_hindi_names
        spoken = approved_hindi_names(spoken)
    # Protect email tokens through punctuation/script normalization.
    protected_emails: list[tuple[str, str]] = []
    def protect_email(match):
        marker = f"\ue200{len(protected_emails)}\ue201"
        protected_emails.append((marker, match.group(0)))
        return marker
    spoken = re.sub(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])", protect_email, spoken)
    # Expand uncommon mixed-case acronym tokens using their capitalization
    # pattern, not a company-specific spelling dictionary.
    if not hindi:
        spoken = re.sub(
            r"\b([A-Z]{2,}[a-z][A-Z]?)\b",
            lambda match: " ".join(match.group(1).upper()),
            spoken,
        )
    protected_names: list[tuple[str, str]] = []
    normalized_names = {
        normalized
        for name in proper_names
        if (normalized := normalize_lead_name(name))
    }
    for index, name in enumerate(sorted(normalized_names, key=len, reverse=True)):
        # When phonetic_english=True (Hindi Piper TTS), allow pure-ASCII dynamic
        # names (company/founder/lead) to transliterate into Devanagari phonetics
        # while still protecting non-ASCII names/scripts verbatim.
        if hindi and phonetic_english and name.isascii():
            continue
        marker = f"\ue000{chr(0xE100 + index)}\ue001"
        updated, count = re.subn(re.escape(name), marker, spoken, flags=re.IGNORECASE)
        if count:
            spoken = updated
            protected_names.append((marker, name))
    for abbreviation, (hindi_form, english_form) in _TECHNICAL_ABBREVIATIONS.items():
        spoken = re.sub(rf"\b{abbreviation}\b", hindi_form if hindi else english_form, spoken, flags=re.IGNORECASE)
    if hindi:
        spoken = re.sub(r"\bdo(?=\s+min(?:ute|utes|it)\b)", "\u0926\u094b", spoken, flags=re.IGNORECASE)
        matches = list(re.finditer(r"[A-Za-z]+", spoken))
        for index in reversed(range(len(matches))):
            match = matches[index]
            following = matches[index + 1].group(0) if index + 1 < len(matches) else ""
            replacement_word = _roman_hindi_word(
                match.group(0), following, phonetic_english=phonetic_english
            )
            spoken = spoken[:match.start()] + replacement_word + spoken[match.end():]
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
    spoken = re.sub(r"\)(?=\s*[,.;:!?]|$)", "", spoken)
    for marker, name in protected_names:
        spoken = spoken.replace(marker, name)
    for marker, email in protected_emails:
        spoken = spoken.replace(marker, email)
    return re.sub(r"\s+", " ", spoken).strip()


def repair_mojibake_text(text: str) -> str:
    """Repair common UTF-8 punctuation decoded through legacy code pages.

    This deliberately targets recognizable corruption markers only; valid
    Unicode (including Devanagari and names) is otherwise preserved verbatim.
    """
    if not text:
        return text
    replacements = (
        ("ІГÇÖ", "I’"), ("іГÇÖ", "i’"),
        ("ΓÇÖ", "’"), ("ΓÇô", "–"), ("ΓÇ£", "“"), ("ΓÇ¥", "”"),
        ("â€™", "’"), ("â€˜", "‘"), ("â€œ", "“"), ("â€�", "”"),
        ("ÇÖ", "’"),
    )
    repaired = text
    for broken, corrected in replacements:
        repaired = repaired.replace(broken, corrected)
    # A common STT/encoding artifact turns “you’d” into “your’d”.
    repaired = re.sub(r"\byour[’']d\b", "you’d", repaired, flags=re.IGNORECASE)
    return unicodedata.normalize("NFC", repaired)


_LEAD_NAME_PLACEHOLDERS = {
    "na", "n a", "n/a", "none", "null", "unknown", "not known",
    "not provided", "no name", "lead", "lead name", "customer",
    "customer name", "direct dial", "anonymous", "test", "undefined",
}


def normalize_lead_name(value: Optional[str], *, max_length: int = 80) -> str:
    """Return a safe, readable dynamic lead name, or empty for missing placeholders."""
    if not isinstance(value, str) or not value.strip():
        return ""
    candidate = unicodedata.normalize("NFC", html.unescape(value))
    # CRM values sometimes arrive as HTML or template placeholders.
    candidate = re.sub(r"<[^>]*>|\{\{.*?\}\}|\[\[.*?\]\]", " ", candidate)
    candidate = re.sub(r"[\x00-\x1f\x7f]", " ", candidate)
    candidate = "".join(
        character
        if character.isspace()
        or unicodedata.category(character)[0] in {"L", "N", "M"}
        or character in ".'’-"
        else " "
        for character in candidate
    )
    candidate = re.sub(r"\s+", " ", candidate).strip(" .,'’;:!?-\t\r\n")
    if not candidate or candidate.casefold() in _LEAD_NAME_PLACEHOLDERS:
        return ""
    if max_length < 1:
        return ""
    if len(candidate) > max_length:
        candidate = candidate[:max_length].rsplit(" ", 1)[0].rstrip(" .,'’;- ")
    return candidate


def _normalize_hindi_time(match: re.Match) -> str:
    hour, minute, meridiem = match.groups()
    suffix = " \u0938\u0941\u092c\u0939" if (meridiem or "").upper() == "AM" else " \u0936\u093e\u092e" if (meridiem or "").upper() == "PM" else ""
    return f"{hour} \u092c\u091c\u0915\u0930 {minute} \u092e\u093f\u0928\u091f{suffix}"

def initial_call_language(direction: str, configured_language: str) -> str:
    return "en" if direction == "outbound" else configured_language.strip().lower()


def _transcription_language(
    text: str, raw_language: str, current_language: Optional[str] = None,
) -> Optional[str]:
    """Resolve a per-utterance language, prioritizing explicit switch intent and script."""
    if current_language == "hinglish":
        current_language = "hi"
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
    if len(words) == 1 and targets:
        return "en" if "english" in targets else "hi"

    if re.search(r"(?:अंग्रेज़ी|अंग्रेजी).{0,24}(?:बोल|बात|जवाब|जारी)|(?:बोल|बात|जवाब|जारी).{0,24}(?:अंग्रेज़ी|अंग्रेजी)", text or ""):
        return "en"
    if re.search(r"(?:हिंदी|हिन्दी|हिंग्लिश).{0,24}(?:बोल|बात|जवाब|जारी)|(?:बोल|बात|जवाब|जारी).{0,24}(?:हिंदी|हिन्दी|हिंग्लिश)", text or ""):
        return "hi"

    if current_language in {"hi", "en"} and len(words) <= 2 and not any(
        "\u0900" <= char <= "\u097f" for char in text or ""
    ):
        # Short acknowledgements do not establish a new language. Explicit
        # language-switch requests above still take precedence.
        return current_language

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
    if normalized_language and not normalized_language.startswith(("hi", "en")) and current_language in {"hi", "en"}:
        # Do not let a low-confidence foreign-language label move an
        # established Hindi/English call into an unrelated response language.
        return current_language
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
        if isinstance(frame, InterruptionFrame) and self._hangup_after_tts is not None:
            logger.info(
                "plivo_call_hangup_cancelled_by_interruption",
                call_id=self.call_id,
                reason=self._hangup_after_tts,
            )
            self._hangup_after_tts = None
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


class PlivoAudioPlaybackStateProcessor(FrameProcessor):
    """Track when Piper audio is flowing to Plivo for call-scoped barge-in."""

    def __init__(self, state: dict[str, Any]):
        super().__init__(name="plivo-audio-playback-state")
        self.state = state

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame) and not self.state.get("wire_tracking"):
            now = time.monotonic()
            previous_end = self.state.get("playback_until", now)
            if not isinstance(previous_end, (int, float)) or previous_end < now:
                previous_end = now
            sample_rate = max(1, int(getattr(frame, "sample_rate", PIPELINE_SAMPLE_RATE) or PIPELINE_SAMPLE_RATE))
            channels = max(1, int(getattr(frame, "num_channels", 1) or 1))
            duration = len(frame.audio) / (sample_rate * channels * 2)
            self.state["playback_until"] = previous_end + duration
        elif isinstance(frame, InterruptionFrame):
            self.state["playback_until"] = 0.0
        await self.push_frame(frame, direction)


def _greeting_cache_key(text: str, voice: str, language: str, sample_rate: int) -> tuple[str, str, str, int]:
    return (text, voice, language, sample_rate)


def get_cached_greeting_audio(*, text: str, voice: str, language: str) -> Optional[bytes]:
    return _GREETING_AUDIO_CACHE.get(_greeting_cache_key(text, voice, language, PIPELINE_SAMPLE_RATE))


async def warmup_plivo_greetings(
    voices: dict[str, Any], *, proper_names: tuple[str, ...] | list[str] = (),
    agent_name: Optional[str] = None, company_name: Optional[str] = None,
    spoken_company_name: Optional[str] = None, gender: Optional[str] = None,
) -> dict[str, dict[str, float | int]]:
    """Synthesize and cache both greetings, then validate Plivo μ-law serialization."""
    from app.providers.voice.tts.piper import resample_pcm16, synthesize_native_pcm, voice_id_for_language

    results: dict[str, dict[str, float | int]] = {}
    async with _GREETING_CACHE_LOCK:
        for language, voice_key in (("hi", "hi"), ("en", "en")):
            text = greeting_for_language(
                language,
                agent_name=agent_name,
                company_name=company_name,
                spoken_company_name=spoken_company_name,
                gender=gender,
            )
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
            speech_text = normalize_piper_speech_text(
                text,
                language,
                proper_names=proper_names,
                phonetic_english=(voice_key == "hi"),
            )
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

    def configure_audio_playback_state(self, state: dict, *, call_id: str) -> None:
        self._playback_state = state
        self._trace_call_id = call_id
        self._last_audio_turn = None
        state["wire_tracking"] = True

    async def serialize(self, frame: Frame) -> Optional[str | bytes]:
        payload = await super().serialize(frame)
        state = getattr(self, "_playback_state", None)
        if state is not None and payload:
            if isinstance(frame, InterruptionFrame):
                state["playback_until"] = 0.0
            else:
                message = json.loads(payload)
                if isinstance(message, dict) and message.get("event") == "playAudio":
                    import base64
                    duration = len(base64.b64decode(message["media"]["payload"])) / PLIVO_SAMPLE_RATE
                    now = time.monotonic()
                    state["playback_until"] = max(now, state.get("playback_until", 0.0)) + duration
                    turn = state.get("turn_id", 0)
                    if turn != self._last_audio_turn:
                        self._last_audio_turn = turn
                        logger.info("plivo_turn_first_outbound_audio_frame", call_id=self._trace_call_id,
                                    turn_id=turn, monotonic_ns=time.monotonic_ns(), sample_rate=PLIVO_SAMPLE_RATE)
        return payload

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
        persist_callback=None,
    ):
        super().__init__(name="plivo-transcript-capture")
        self.call_id = call_id
        self.started_at = time.monotonic()
        self.segments = segments if segments is not None else []
        self.capture_customer = capture_customer
        self.capture_assistant = capture_assistant
        self.persist_callback = persist_callback

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        captured = None
        if self.capture_customer and isinstance(frame, TranscriptionFrame) and frame.text.strip():
            captured = {
                "speaker": "customer",
                "text": frame.text.strip(),
                "started_at_ms": int((time.monotonic() - self.started_at) * 1000),
            }
        elif self.capture_assistant and isinstance(frame, TTSSpeakFrame) and getattr(frame, "text", "").strip():
            captured = {
                "speaker": "ai",
                "text": frame.text.strip(),
                "started_at_ms": int((time.monotonic() - self.started_at) * 1000),
            }
        if captured is not None:
            if self.segments:
                captured["started_at_ms"] = max(
                    captured["started_at_ms"],
                    int(self.segments[-1].get("started_at_ms", 0)) + 1,
                )
            captured["ordinal"] = len(self.segments)
            self.segments.append(captured)
            if self.persist_callback is not None:
                try:
                    await self.persist_callback([captured])
                except Exception as exc:
                    # Keep the frame flowing; the in-memory snapshot is retried
                    # by terminal callback or WebSocket cleanup.
                    logger.error(
                        "plivo_stream_transcript_turn_persist_failed",
                        call_id=self.call_id,
                        ordinal=captured["ordinal"],
                        error_type=type(exc).__name__,
                    )
        await self.push_frame(frame, direction)


class TranscriptionLanguageState:
    """Per-call language hint shared from STT output to the Piper TTS adapter."""

    def __init__(self):
        self.language: Optional[str] = None


class TranscriptionLanguageRouter(FrameProcessor):
    """Remember each recognized utterance language without changing its frame."""

    def __init__(self, state: TranscriptionLanguageState, *, call_id: str, playback_state=None):
        super().__init__(name="plivo-transcription-language-router")
        self.state = state
        self.call_id = call_id
        self.playback_state = playback_state

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            raw_language = str(getattr(frame, "language", None) or "").strip().lower()
            detected_language = _transcription_language(frame.text, raw_language, self.state.language)
            if detected_language:
                self.state.language = detected_language
                if self.playback_state is not None:
                    self.playback_state["language"] = detected_language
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
        self.proper_names: tuple[str, ...] = ()
        self._piper_contexts: set[str] = set()
        self._piper_audio_contexts: set[str] = set()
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
        return "hi" if self.language in {"hi", "hinglish"} else "en"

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
        self._piper_contexts.add(context_id)
        started_at = time.perf_counter()
        voice_key = self._voice_key_for_text(text)
        language = "hi" if voice_key == "hi" else "en"
        voice_id = voice_id_for_language(language)
        cached = get_cached_greeting_audio(text=text, voice=voice_id, language=language)
        logger.info(
            "plivo_piper_synthesis_started",
            call_id=self.call_id,
            context_id=context_id,
            voice_id=voice_id,
            sample_rate=PIPELINE_SAMPLE_RATE,
            cache_hit=bool(cached),
        )
        generated_bytes = 0
        first_audio_at = None
        synthesis_status = "completed"
        try:
            if cached:
                # 20 ms frames keep the cached opening prompt incremental on the wire.
                frame_bytes = PIPELINE_SAMPLE_RATE * 2 // 50
                aligned = cached[: len(cached) - len(cached) % 2]
                for offset in range(0, len(aligned), frame_bytes):
                    chunk = aligned[offset : offset + frame_bytes]
                    if chunk:
                        if first_audio_at is None:
                            first_audio_at = time.perf_counter()
                            logger.info("plivo_turn_first_piper_audio_frame", call_id=self.call_id,
                                        monotonic_ns=time.monotonic_ns(),
                                        elapsed_ms=round((first_audio_at-started_at)*1000, 1))
                        generated_bytes += len(chunk)
                        self._piper_audio_contexts.add(context_id)
                        yield TTSAudioRawFrame(
                            audio=chunk,
                            sample_rate=PIPELINE_SAMPLE_RATE,
                            num_channels=1,
                            context_id=context_id,
                        )
                return

            voice = self.voices[voice_key]
            speech_text = normalize_piper_speech_text(
                text,
                language,
                proper_names=self.proper_names,
                phonetic_english=(voice_key == "hi"),
            )
            if voice_key == "en":
                from app.voice_pipeline.approved_pronunciation import english_voice_for_text
                voice = english_voice_for_text(voice, speech_text)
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
                    if first_audio_at is None:
                        first_audio_at = time.perf_counter()
                        logger.info("plivo_turn_first_piper_audio_frame", call_id=self.call_id,
                                    monotonic_ns=time.monotonic_ns(),
                                    elapsed_ms=round((first_audio_at-started_at)*1000, 1))
                    generated_bytes += len(frame.audio)
                    self._piper_audio_contexts.add(context_id)
                yield frame
        except (asyncio.CancelledError, GeneratorExit):
            synthesis_status = "cancelled"
            self._piper_contexts.discard(context_id)
            logger.info("plivo_piper_synthesis_cancelled", call_id=self.call_id, context_id=context_id, generated_pcm_bytes=generated_bytes)
            raise
        except Exception as exc:
            synthesis_status = "failed"
            logger.error(
                "plivo_piper_synthesis_failed",
                call_id=self.call_id,
                context_id=context_id,
                voice_id=voice_id,
                error_type=type(exc).__name__,
                exc_info=True,
            )
        finally:
            if generated_bytes == 0 and synthesis_status == "completed":
                synthesis_status = "empty_audio"
                logger.error("plivo_piper_empty_audio", call_id=self.call_id, context_id=context_id, voice_id=voice_id)
            logger.info(
                "plivo_piper_synthesis_completed",
                call_id=self.call_id,
                context_id=context_id,
                voice_id=voice_id,
                status=synthesis_status,
                generated_pcm_bytes=generated_bytes,
                elapsed_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )

    async def _record_context_audio_outcome(self, context_id: str, received_audio: bool) -> None:
        """Only report silent contexts for which Piper received speech text."""
        synthesized = context_id in self._piper_contexts
        self._piper_contexts.discard(context_id)
        generated_audio = context_id in self._piper_audio_contexts
        self._piper_audio_contexts.discard(context_id)
        received_audio = received_audio or generated_audio
        if not received_audio and not synthesized:
            logger.debug("plivo_piper_empty_audio_context_ignored", call_id=self.call_id, context_id=context_id)
            return
        await super()._record_context_audio_outcome(context_id, received_audio)

def build_plivo_pipeline(
    transport,
    *,
    call_id: str,
    piper_voices: dict[str, Any],
    language: str = "hi",
    agent_name: Optional[str] = None,
    agent_gender: Optional[str] = None,
    company_name: Optional[str] = None,
    spoken_company_name: Optional[str] = None,
    lead_name: Optional[str] = None,
    direction: str = "outbound",
    stt_processor: Optional[FrameProcessor] = None,
    llm_processor: Optional[FrameProcessor] = None,
    schedule_callback_handler=None,
    check_calendar_handler=None,
    book_meeting_handler=None,
    hangup_handler=None,
    grounding_provider=None,
    transcript_persistor=None,
    audio_serializer=None,
    call_active_handler=None,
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
    playback_state = {"playback_until": 0.0}
    configure_playback_state = getattr(stt, "configure_audio_playback_state", None)
    if callable(configure_playback_state):
        configure_playback_state(playback_state)
    if direction == "outbound" and callable(getattr(stt, "configure_adaptive_language", None)):
        stt.configure_adaptive_language()
    if audio_serializer is not None:
        audio_serializer.configure_audio_playback_state(playback_state, call_id=call_id)
    if callable(getattr(llm, "configure_call_lifecycle", None)):
        llm.configure_call_lifecycle(playback_state=playback_state, call_active_handler=call_active_handler)
    configure_actions = getattr(llm, "configure_call_actions", None)
    if callable(configure_actions):
        configure_actions(
            schedule_callback_handler=schedule_callback_handler,
            check_calendar_handler=check_calendar_handler,
            book_meeting_handler=book_meeting_handler,
        )
    configure_identity = getattr(llm, "configure_call_identity", None)
    if callable(configure_identity):
        configure_identity(
            agent_name=agent_name,
            gender=agent_gender or settings.VOICE_AGENT_GENDER,
            company_name=company_name or "your organization",
            direction=direction,
        )
    configure_stt_context = getattr(stt, "configure_call_context", None)
    if callable(configure_stt_context):
        configure_stt_context(
            company_name=company_name or spoken_company_name or "",
            lead_name=normalize_lead_name(lead_name),
            domain_terms=re.split(r"[,;\n]", getattr(settings, "GROQ_STT_CONTEXT_HINTS", "") or ""),
            default_language=language,
        )
    configure_grounding = getattr(llm, "configure_grounding_provider", None)
    if not isinstance(llm, MockLLMProcessor):
        if grounding_provider is None or not callable(configure_grounding):
            raise RuntimeError("Live Plivo LLM requires a tenant-scoped knowledge grounding provider.")
        configure_grounding(grounding_provider, default_language=language)
    language_state = TranscriptionLanguageState()
    language_state.language = "hi" if language in {"hi", "hinglish"} else "en"
    playback_state["language"] = language_state.language
    language_router = TranscriptionLanguageRouter(language_state, call_id=call_id, playback_state=playback_state)
    tts = PiperPipecatTTSService(
        piper_voices,
        call_id=call_id,
        language=language,
        language_state=language_state,
    )
    tts.proper_names = tuple(
        name for value in (lead_name, company_name, spoken_company_name, agent_name)
        if (name := normalize_lead_name(value))
    )
    transcript = CallTranscriptCaptureProcessor(call_id=call_id, persist_callback=transcript_persistor)
    customer_capture = CallTranscriptCaptureProcessor(
        call_id=call_id,
        segments=transcript.segments,
        capture_customer=True,
        capture_assistant=False,
        persist_callback=transcript_persistor,
    )
    assistant_capture = CallTranscriptCaptureProcessor(
        call_id=call_id,
        segments=transcript.segments,
        capture_customer=False,
        capture_assistant=True,
        persist_callback=transcript_persistor,
    )
    call_actions = PlivoCallActionProcessor(call_id=call_id, hangup_handler=hangup_handler)
    playback_tracker = PlivoAudioPlaybackStateProcessor(playback_state)
    pipeline = Pipeline([
        transport.input(), stt, language_router, customer_capture, llm,
        assistant_capture, tts, playback_tracker, call_actions, transport.output()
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
    direction: str = "outbound",
) -> str:
    """Build a short, natural tenant-configured opening for a live call."""
    def clean_identity(value: Optional[str], fallback: str, limit: int) -> str:
        candidate = " ".join((value or fallback).split())
        candidate = re.sub(r"[^\w\s.'&\u2019-]", "", candidate, flags=re.UNICODE)
        return candidate.strip(" .,:;!?'-\u2019")[:limit] or fallback

    agent_name = clean_identity(agent_name, "", 60)
    spoken_agent_name = (
        "\u0930\u093f\u092f\u093e"
        if language in {"hi", "hinglish"} and agent_name.casefold() == "riya"
        else agent_name
    )
    company_name = clean_identity(company_name, "your organization", 120)
    spoken_company = clean_identity(spoken_company_name, company_name, 120)
    is_feminine = (gender or "female").strip().lower() != "male"
    cleaned_lead_name = normalize_lead_name(lead_name)
    if direction == "inbound":
        if language == "en":
            intro = f"This is {agent_name} from {company_name}." if agent_name else f"I'm calling from {company_name}."
            return f"Hello! {intro} How can I help you? May I ask your name?"
        if language == "hinglish":
            speaking = "rahi" if is_feminine else "raha"
            help_verb = "sakti" if is_feminine else "sakta"
            return (f"Namaste! Main {spoken_agent_name}, {spoken_company} se bol {speaking} hoon. "
                    f"Bataiye, main aapki kya help kar {help_verb} hoon? Aap apna naam batayenge?")
        speaking = "\u0930\u0939\u0940" if is_feminine else "\u0930\u0939\u093e"
        help_verb = "\u0938\u0915\u0924\u0940" if is_feminine else "\u0938\u0915\u0924\u093e"
        return (
            f"\u0928\u092e\u0938\u094d\u0924\u0947! \u092e\u0948\u0902 {spoken_agent_name}, {spoken_company} "
            f"\u0938\u0947 \u092c\u094b\u0932 {speaking} \u0939\u0942\u0901\u0964 "
            f"\u092c\u0924\u093e\u0907\u090f, \u092e\u0948\u0902 \u0906\u092a\u0915\u0940 "
            f"\u0915\u094d\u092f\u093e \u092e\u0926\u0926 \u0915\u0930 {help_verb} \u0939\u0942\u0901? "
            "\u0915\u0943\u092a\u092f\u093e \u0905\u092a\u0928\u093e \u0928\u093e\u092e \u092c\u0924\u093e\u0907\u090f\u0964"
        )
    salutation = f" {cleaned_lead_name}" if cleaned_lead_name else ""
    if direction == "inbound":
        if language == "en":
            return f"Hello{salutation}! This is {agent_name} from {company_name}. How can I help you?"
        if language == "hinglish":
            speaking = "rahi" if is_feminine else "raha"
            can_help = "sakti" if is_feminine else "sakta"
            return f"Namaste{salutation}! Main {agent_name}, {spoken_company} se bol {speaking} hoon. Bataiye, main aapki kya help kar {can_help} hoon?"
        speaking = "रही" if is_feminine else "रहा"
        can_help = "सकती" if is_feminine else "सकता"
        return (
            f"नमस्ते{salutation}! मैं {agent_name}, {spoken_company} से बोल {speaking} हूँ। "
            f"बताइए, मैं आपकी क्या मदद कर {can_help} हूँ?"
        )
    if language == "en":
        identity = f"This is {agent_name} from {company_name}" if agent_name else f"I'm calling from {company_name}"
        purpose = (
            "I'm calling about AI, cybersecurity and compliance services. "
            if company_name.casefold() == settings.VOICE_COMPANY_NAME.strip().casefold() else ""
        )
        return f"Hello{salutation}! {identity}. {purpose}Do you have two minutes to talk?"
    if language == "hinglish":
        verb = "rahi" if is_feminine else "raha"
        identity = f"Main {spoken_agent_name}, {spoken_company} se bol {verb} hoon" if agent_name else f"Main {spoken_company} se baat {verb} hoon"
        purpose = (
            "AI, cybersecurity aur compliance ki zarooraton par baat karni thi. "
            if company_name.casefold() == settings.VOICE_COMPANY_NAME.strip().casefold() else ""
        )
        return f"Namaste{salutation}! {identity}. {purpose}Kya abhi do minute baat karna theek rahega?"
    verb = "\u0930\u0939\u0940" if is_feminine else "\u0930\u0939\u093e"
    identity = (
        f"\u092e\u0948\u0902 {spoken_agent_name}, {spoken_company} \u0938\u0947 \u092c\u094b\u0932 {verb} \u0939\u0942\u0901"
        if agent_name else
        f"\u092e\u0948\u0902 {spoken_company} \u0938\u0947 \u092c\u093e\u0924 {verb} \u0939\u0942\u0901"
    )
    purpose = (
        "AI, साइबर सुरक्षा और कंप्लायंस की ज़रूरतों पर बात करनी थी। "
        if company_name.casefold() == settings.VOICE_COMPANY_NAME.strip().casefold() else ""
    )
    return (
        f"\u0928\u092e\u0938\u094d\u0924\u0947{salutation}! "
        f"{identity}\u0964 {purpose}\u0915\u094d\u092f\u093e \u0905\u092d\u0940 "
        "\u0926\u094b \u092e\u093f\u0928\u091f \u092c\u093e\u0924 \u0915\u0930\u0928\u093e \u0920\u0940\u0915 \u0930\u0939\u0947\u0917\u093e?"
    )
