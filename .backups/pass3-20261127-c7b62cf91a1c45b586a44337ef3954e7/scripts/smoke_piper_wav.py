"""Generate local, synthetic Piper WAV samples without calling any provider."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
import wave
from pathlib import Path


def _api_root() -> Path:
    script_parent = Path(__file__).resolve().parents[1]
    for candidate in (script_parent / "apps" / "api", script_parent):
        if (candidate / "app" / "api" / "v1" / "plivo.py").is_file():
            return candidate
    raise RuntimeError("Could not locate the backend app directory.")


sys.path.insert(0, str(_api_root()))

from app.core.config import settings  # noqa: E402


def main() -> int:
    if importlib.util.find_spec("piper") is None:
        print(json.dumps({"status": "unavailable", "reason": "piper-tts is not installed"}))
        return 2

    voice_assets = {
        "hi": settings.PIPER_HINDI_VOICE,
        "en": settings.PIPER_ENGLISH_VOICE,
    }
    missing = [
        f"{voice}.onnx"
        for voice in voice_assets.values()
        if not (Path(settings.PIPER_VOICE_DIR) / f"{voice}.onnx").is_file()
        or not (Path(settings.PIPER_VOICE_DIR) / f"{voice}.onnx.json").is_file()
    ]
    if missing:
        print(json.dumps({"status": "unavailable", "reason": "configured Piper assets are missing", "missing_models": missing}))
        return 2

    from app.providers.voice.tts.piper import load_voice, synthesize_native_pcm  # noqa: E402
    try:
        from app.voice_pipeline.plivo_stream import normalize_piper_speech_text  # noqa: E402
    except ImportError:
        # A running image may predate the current workspace normalization code.
        # The caller can stage that source beside this helper without replacing
        # the active application module or restarting its process.
        staged_source = Path(__file__).with_name("plivo_stream_pass2.py")
        if not staged_source.is_file():
            raise RuntimeError(
                "The running image has no speech normalizer; stage the current "
                "plivo_stream.py beside this helper as plivo_stream_pass2.py."
            )
        staged_spec = importlib.util.spec_from_file_location("plivo_stream_pass2", staged_source)
        if staged_spec is None or staged_spec.loader is None:
            raise RuntimeError("Could not load the staged speech normalizer source.")
        staged_module = importlib.util.module_from_spec(staged_spec)
        staged_spec.loader.exec_module(staged_module)
        normalize_piper_speech_text = staged_module.normalize_piper_speech_text

    samples = (
        ("hindi_intro", "नमस्ते, मैं आपकी automated voice assistant हूँ।", "hi"),
        ("everyday_hindi", "हाँ, बिल्कुल। मैं आपको आसान तरीके से समझा देती हूँ।", "hi"),
        ("roman_hindi", "namaste, aapki meeting kal hogi.", "hi"),
        ("hinglish", "Cloud migration aur customer support ke baare mein bataiye.", "hi"),
        ("english_technical", "Our API connects CRM records to the cloud platform.", "en"),
        ("numbers_currency", "Is plan ki keemat ₹ 1,250 hai.", "hi"),
        ("product_name", "Secure Cloud Gateway customer support ke saath aata hai.", "hi"),
        ("date_time", "Aapki meeting 14/12/2026 ko 3:30 PM par hai.", "hi"),
        ("phone_number", "Call us on +91 98765 43210.", "hi"),
        ("feminine_agreement", "Main aapko details bhej dungi.", "hi"),
    )
    output_dir = Path(tempfile.mkdtemp(prefix="voxai-piper-wav-"))
    records = []
    for label, canonical_text, language in samples:
        voice_id = voice_assets[language]
        voice = load_voice(voice_id)
        spoken_text = normalize_piper_speech_text(canonical_text, language)
        started = time.perf_counter()
        pcm = synthesize_native_pcm(voice, spoken_text)
        elapsed = time.perf_counter() - started
        if not pcm or len(pcm) % 2:
            raise RuntimeError(f"Piper returned invalid PCM for sample {label}.")
        sample_rate = int(voice.config.sample_rate)
        duration = len(pcm) / 2 / sample_rate
        wav_path = output_dir / f"{label}.wav"
        with wave.open(str(wav_path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm)
        with wave.open(str(wav_path), "rb") as wav_file:
            verified_rate = wav_file.getframerate()
            verified_frames = wav_file.getnframes()
            verified_width = wav_file.getsampwidth()
            verified_channels = wav_file.getnchannels()
        if verified_rate != sample_rate or verified_frames == 0 or verified_width != 2 or verified_channels != 1:
            raise RuntimeError(f"WAV header verification failed for sample {label}.")
        records.append({
            "label": label,
            "voice_id": voice_id,
            "canonical_text": canonical_text,
            "spoken_text": spoken_text,
            "wav_path": str(wav_path),
            "sample_rate_hz": verified_rate,
            "duration_seconds": round(verified_frames / verified_rate, 3),
            "pcm_bytes": len(pcm),
            "synthesis_seconds": round(elapsed, 3),
            "real_time_factor": round(elapsed / duration, 3) if duration else None,
        })

    print(json.dumps({"status": "ok", "output_dir": str(output_dir), "samples": records}, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
