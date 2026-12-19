"""Offline regression tests for Piper voice loading and startup warmup."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from app.core.config import settings
from app.providers.voice.tts import piper


def test_configured_piper_voices_load_once_on_cpu(monkeypatch):
    calls = []
    voice_dir = "offline-test-voices"

    class FakeVoice:
        @staticmethod
        def load(path, *, use_cuda):
            calls.append((str(path), use_cuda))
            return SimpleNamespace(path=str(path))

    monkeypatch.setitem(sys.modules, "piper", SimpleNamespace(PiperVoice=FakeVoice))
    monkeypatch.setattr(settings, "PIPER_VOICE_DIR", voice_dir)
    monkeypatch.setattr(settings, "PIPER_HINDI_VOICE", "hi_IN-priyamvada-medium")
    monkeypatch.setattr(settings, "PIPER_ENGLISH_VOICE", "en_US-kristin-medium")
    monkeypatch.setattr(piper.Path, "is_file", lambda _path: True)
    piper._VOICES.clear()

    loaded = piper.load_configured_voices()
    again = piper.load_configured_voices()

    assert loaded == again
    assert set(loaded) == {"hi", "en"}
    assert calls == [
        (str(Path(voice_dir) / "hi_IN-priyamvada-medium.onnx"), False),
        (str(Path(voice_dir) / "en_US-kristin-medium.onnx"), False),
    ]


def test_configured_piper_voices_fail_if_build_assets_are_missing(monkeypatch):
    monkeypatch.setattr(settings, "PIPER_VOICE_DIR", "missing-test-voices")
    monkeypatch.setattr(settings, "PIPER_HINDI_VOICE", "missing-hi")
    monkeypatch.setattr(settings, "PIPER_ENGLISH_VOICE", "missing-en")

    try:
        piper.load_configured_voices()
    except FileNotFoundError as exc:
        assert "missing-hi" in str(exc)
    else:
        raise AssertionError("Missing build-time Piper assets must fail startup warmup.")


def test_piper_provider_skips_blank_text_without_loading_voice(monkeypatch):
    def unexpected_voice_load(_voice_id):
        raise AssertionError("Blank TTS input must not load a Piper voice.")

    monkeypatch.setattr(piper, "load_voice", unexpected_voice_load)
    result = asyncio.run(piper.PiperTTSProvider().synthesize(text=" \t\n "))

    assert result.audio_bytes == b""
    assert result.metrics.chunk_count == 0


def test_piper_startup_warmup_sets_ready_only_after_assets_and_greetings(monkeypatch):
    from app import main
    from app.providers.voice.tts import piper as piper_module
    from app.voice_pipeline import plivo_stream, vad

    voices = {"hi": object(), "en": object()}
    monkeypatch.setattr(piper_module, "load_configured_voices", lambda: voices)
    monkeypatch.setattr(piper_module, "register_loaded_voices", lambda _voices: None)

    async def greetings(_voices):
        return {
            "hi": {"synthesis_ms": 1.0, "serialization_ms": 1.0, "audio_bytes": 2},
            "en": {"synthesis_ms": 1.0, "serialization_ms": 1.0, "audio_bytes": 2},
        }

    monkeypatch.setattr(plivo_stream, "warmup_plivo_greetings", greetings)
    monkeypatch.setattr(vad, "warmup_silero_vad", lambda: "test-vad")
    app = FastAPI()
    app.state.piper_ready = False

    asyncio.run(main._warm_piper_in_background(app))

    assert app.state.piper_ready is True
    assert app.state.piper_voices is voices
