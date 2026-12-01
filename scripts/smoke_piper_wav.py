"""Create three local Piper WAVs under .tmp_audio; this never calls a provider."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import time
import wave
from pathlib import Path


def _api_root() -> Path:
    here = Path(__file__).resolve()
    for candidate in (here.parents[1] / "apps" / "api", here.parents[1], Path("/app")):
        if (candidate / "app" / "api" / "v1" / "plivo.py").is_file():
            return candidate
    raise RuntimeError("Could not locate the backend app directory.")


def _normalizer(path: Path | None):
    if path:
        spec = importlib.util.spec_from_file_location("voxai_staged_normalizer", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load staged normalizer source.")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.normalize_piper_speech_text
    from app.voice_pipeline.plivo_stream import normalize_piper_speech_text
    return normalize_piper_speech_text


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parents[1] / ".tmp_audio")
    parser.add_argument("--normalizer-path", type=Path)
    parser.add_argument("--only", choices=("test_english_raw.wav", "test_hindi_raw.wav", "test_hinglish_raw.wav"), help="Synthesize one sample for sequential CPU runs.")
    args = parser.parse_args()
    sys.path.insert(0, str(_api_root()))
    from app.core.config import settings
    if importlib.util.find_spec("piper") is None:
        print(json.dumps({"status": "unavailable", "reason": "piper-tts is not installed"}))
        return 2
    from app.providers.voice.tts.piper import load_voice, synthesize_native_pcm
    normalize = _normalizer(args.normalizer_path)
    samples = (
        ("test_english_raw.wav", "Hello! This is your automated voice assistant. I can help with CRM follow-ups.", "en"),
        ("test_hindi_raw.wav", "\u0928\u092e\u0938\u094d\u0924\u0947! \u0915\u094d\u092f\u093e \u0905\u092d\u0940 \u0926\u094b \u092e\u093f\u0928\u091f \u092c\u093e\u0924 \u0915\u0930\u0928\u093e \u0920\u0940\u0915 \u0930\u0939\u0947\u0917\u093e?", "hi"),
        ("test_hinglish_raw.wav", "Namaste! Kya abhi do minute baat karna theek rahega? Kal vah chalega, hum kaam karenge, aur main sochungi.", "hinglish"),
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.only:
        samples = tuple(sample for sample in samples if sample[0] == args.only)
    voice_ids = {"hi": settings.PIPER_HINDI_VOICE, "en": settings.PIPER_ENGLISH_VOICE}
    voices = {}
    results = []
    for filename, canonical_text, language in samples:
        voice_key = "hi" if language in {"hi", "hinglish"} else "en"
        voice_id = voice_ids[voice_key]
        if voice_key not in voices:
            voices[voice_key] = load_voice(voice_id)
        voice = voices[voice_key]
        spoken_text = normalize(canonical_text, language)
        print(json.dumps({"event": "piper_sample_started", "file": filename, "language": language, "voice_id": voice_id}), flush=True)
        started = time.perf_counter()
        pcm = synthesize_native_pcm(voice, spoken_text)
        synthesis_seconds = time.perf_counter() - started
        if not pcm or len(pcm) % 2:
            raise RuntimeError(f"Piper returned invalid PCM for {filename}.")
        rate = int(voice.config.sample_rate)
        wav_path = args.output_dir / filename
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=args.output_dir)
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        try:
            with wave.open(str(temporary_path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(rate)
                output.writeframes(pcm)
            with wave.open(str(temporary_path), "rb") as check:
                frames, checked_rate, width, channels = check.getnframes(), check.getframerate(), check.getsampwidth(), check.getnchannels()
            if frames <= 0 or checked_rate != rate or width != 2 or channels != 1:
                raise RuntimeError(f"WAV validation failed for {filename}.")
            os.replace(temporary_path, wav_path)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()
        duration = frames / checked_rate
        result = {
            "language": language, "voice_id": voice_id, "original_text": canonical_text,
            "normalized_spoken_text": spoken_text, "file_path": str(wav_path.resolve()),
            "sample_rate_hz": checked_rate, "duration_seconds": round(duration, 3),
            "bytes": wav_path.stat().st_size, "synthesis_seconds": round(synthesis_seconds, 3),
            "real_time_factor": round(synthesis_seconds / duration, 3),
        }
        results.append(result)
        print(json.dumps({"event": "piper_sample_completed", **result}, ensure_ascii=True), flush=True)
    print(json.dumps({"status": "ok", "samples": results}, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
