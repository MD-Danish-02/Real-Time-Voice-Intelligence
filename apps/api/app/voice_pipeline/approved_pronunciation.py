"""Manually approved speech-only exceptions; never used for knowledge or storage."""
import copy
import re
from types import MethodType

# Approved by listening to name-approval/hi-A and english-clarity/en-phonetic WAVs.
_NAMES = (
    ("Parveen Kumar Arora", "परवीन कुमार अरोड़ा", "pəɹvˈiːn kʊmˈɑːɹ əɹˈoːɹɑː"),
    ("Bhawna Narula", "भावना नरूला", "bˈɑːvnɑː nəɹˈuːlɑː"),
)
_PATTERNS = tuple(re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.I) for name, _, _ in _NAMES)


def approved_hindi_names(text: str) -> str:
    for pattern, (_, hindi, _) in zip(_PATTERNS, _NAMES):
        text = pattern.sub(lambda _: hindi, text)
    return text


def english_voice_for_text(voice, text: str):
    """Share read-only ONNX assets, not mutable phonemizer/configuration state."""
    selected = [(name, ipa) for pattern, (name, _, ipa) in zip(_PATTERNS, _NAMES) if pattern.search(text)]
    if not selected or not callable(getattr(voice, "phonemize", None)):
        return voice
    replacements = tuple(("".join(voice.phonemize(name)[0]), ipa) for name, ipa in selected)
    inventory = voice.config.phoneme_id_map
    if any(phone not in inventory for _, ipa in replacements for phone in ipa):
        raise ValueError("Approved English pronunciation contains unsupported Piper phonemes")
    request_voice = copy.copy(voice)
    original = voice.phonemize

    def phonemize(_self, value):
        result = []
        for sentence in original(value):
            joined = "".join(sentence)
            for source, target in replacements:
                joined = joined.replace(source, target)
            result.append(list(joined))
        return result

    request_voice.phonemize = MethodType(phonemize, request_voice)
    return request_voice
