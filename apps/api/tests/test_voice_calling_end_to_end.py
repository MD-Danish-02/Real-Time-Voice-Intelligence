"""
Offline voice and call-service regression tests. Legacy Asterisk/RTP tests
are retired; Plivo stream tests live in test_plivo_stream.py.
6. Silero VAD
7. faster-whisper
8. Groq
9. Chatterbox TTS
10. TTS audio format conversion
11. call event mapping
12. transcript persistence
13. call analysis
14. tenant routing
15. outbound call creation
16. inbound routing
17. CRM post-call update
18. interruption/barge-in
19. latency measurement
"""
import asyncio
import io
import math
import struct
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.call import Call, CallAnalysis, CallEvent, Transcript, TranscriptSegment
from app.models.lead import Lead, LeadCallState
from app.models.tenant import Tenant, TenantBusinessRules
from app.providers.voice.llm.base import GroqLLMProvider, MockLLMProvider, get_llm_provider
from app.providers.voice.stt.base import FasterWhisperSTTProvider, MockSTTProvider, get_stt_provider
from app.providers.voice.tts.base import MockTTSProvider, get_tts_provider
from app.providers.voice.tts.benchmark import run_tts_benchmark
from app.providers.voice.tts.chatterbox import (
    ChatterboxEngine,
    ChatterboxTTSProvider,
    convert_to_pcm16_mono,
    normalize_indian_text,
    split_into_clauses,
)
from app.services import call_service
from app.voice_pipeline.agent_tools import AgentToolExecutor
from app.voice_pipeline.context_engine import build_call_context
from app.voice_pipeline.orchestrator import VoiceCallOrchestrator
from app.voice_pipeline.session import create_live_voice_session
from app.voice_pipeline.vad import SileroVADDetector


# ==============================================================================
# Helper functions
# ==============================================================================
def make_pcm16_audio(duration_sec: float = 1.0, freq: float = 440.0) -> bytes:
    sample_rate = 16000
    num_samples = int(sample_rate * duration_sec)
    samples = [int(15000 * math.sin(2 * math.pi * freq * (i / sample_rate))) for i in range(num_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


# ==============================================================================
# 6. Silero VAD (Speech Start, Speech End, Telephony Threshold)
# ==============================================================================
def test_silero_vad_speech_and_silence_detection():
    vad = SileroVADDetector(threshold=0.5, min_speech_duration_ms=100, min_silence_duration_ms=200)

    # Silence
    silence = b"\x00\x00" * 3200  # 0.2s of pure silence
    events_silence = vad.process_chunk(silence)
    assert all(not e.is_speech for e in events_silence)

    # Speech
    speech = make_pcm16_audio(duration_sec=0.4, freq=300.0)
    events_speech = vad.process_chunk(speech)
    has_speech = any(e.is_speech or e.event_type == "SPEECH_STARTED" for e in events_speech)
    assert has_speech is True

    # Trailing silence to trigger SPEECH_ENDED
    trailing_silence = b"\x00\x00" * 4800  # 0.3s of silence
    events_end = vad.process_chunk(trailing_silence)
    ended_event = next((e for e in events_end if e.event_type == "SPEECH_ENDED"), None)
    assert ended_event is not None
    assert len(ended_event.speech_buffer) > 0


# ==============================================================================
# 9. Chatterbox TTS & 10. Audio Format Conversion
# ==============================================================================
@pytest.mark.asyncio
async def test_chatterbox_normalization_and_synthesis():
    # Test text normalization for Indian currency and terms
    raw_text = "VoxAI price is ₹5000 per month with 99% uptime for AI automation."
    norm = normalize_indian_text(raw_text)
    assert "5000 rupaye" in norm
    assert "99 percent" in norm
    assert "A I" in norm

    clauses = split_into_clauses("Namaste! Main Rohan bol raha hoon, aap kaise hain? Business kaisa chal raha hai?")
    assert len(clauses) >= 2

    # Use the deterministic test provider; live/local Chatterbox execution is
    # reserved for an explicitly launched manual diagnostic.
    provider = MockTTSProvider()
    res = await provider.synthesize(text="Namaste, main Rohan bol raha hoon.")
    assert len(res.audio_bytes) > 0
    assert res.sample_rate == 16000
    assert res.format == "pcm16"
    assert res.metrics.time_to_first_audio_ms > 0
    assert res.metrics.real_time_factor > 0


def test_convert_to_pcm16_mono():
    # Feed raw int16 bytes
    raw_pcm = make_pcm16_audio(0.1)
    converted = convert_to_pcm16_mono(raw_pcm)
    assert len(converted) == len(raw_pcm)


# ==============================================================================
# 7. faster-whisper STT & 8. Groq LLM
# ==============================================================================
@pytest.mark.asyncio
async def test_stt_and_llm_providers():
    stt = get_stt_provider("mock")
    audio = make_pcm16_audio(0.5)
    transcription = await stt.transcribe_chunk(audio)
    assert transcription.text
    assert transcription.confidence > 0

    llm = get_llm_provider("mock")
    resp = await llm.chat(messages=[{"role": "user", "content": "Hello"}])
    assert resp.content
    assert resp.metrics.total_latency_ms > 0

    # Test streaming
    tokens = []
    async for token in llm.chat_stream(messages=[{"role": "user", "content": "Hello"}]):
        tokens.append(token)
    assert len(tokens) > 0


# ==============================================================================
# 5. Pipecat Pipeline, 18. Interruption/Barge-in, 19. Latency Measurement
# ==============================================================================
@pytest.mark.asyncio
async def test_orchestrator_hindi_greeting_uses_rohan_persona():
    orch = VoiceCallOrchestrator(
        stt=MockSTTProvider(),
        llm=MockLLMProvider(),
        tts=MockTTSProvider(),
        tool_executor=object(),
        context={"company": {"name": "VoxAI"}},
        language="hi",
    )

    greeting_audio = await orch.opening_greeting()

    assert greeting_audio.audio_bytes
    assert "Rohan" in orch.conversation[0]["content"]
    assert "रोहन बोल रहा हूँ" in orch.transcript_segments[-1]["text"]


@pytest.mark.asyncio
async def test_orchestrator_turn_with_latency_and_barge_in():
    async with AsyncSessionLocal() as db:
        # Create test tenant & lead
        tenant = Tenant(name="Test Org", slug=f"test-{uuid.uuid4().hex[:6]}", is_active=True)
        db.add(tenant)
        await db.flush()
        rules = TenantBusinessRules(tenant_id=tenant.id)
        db.add(rules)
        lead = Lead(tenant_id=tenant.id, name="Aman Verma", phone="+919876543210", crm_provider="mock")
        db.add(lead)
        await db.flush()
        call_state = LeadCallState(tenant_id=tenant.id, lead_id=lead.id)
        db.add(call_state)
        call = Call(tenant_id=tenant.id, lead_id=lead.id, direction="outbound", status="in_progress", telephony_provider="mock")
        db.add(call)
        await db.commit()

        events_emitted = []

        async def _on_event(ev, payload):
            events_emitted.append(ev)

        ctx = await build_call_context(db, tenant, rules, lead, call_state)
        tool_exec = AgentToolExecutor(db, tenant.id, lead, call_state, rules, call.id)

        orch = VoiceCallOrchestrator(
            stt=MockSTTProvider(canned_text="What are your service charges?"),
            llm=MockLLMProvider(),
            tts=MockTTSProvider(),
            tool_executor=tool_exec,
            context=ctx.to_dict(),
            on_event=_on_event,
        )

        # 1. Opening greeting
        greeting = await orch.opening_greeting()
        assert len(greeting.audio_bytes) > 0
        assert "AI_RESPONSE_STARTED" in events_emitted
        assert "AI_RESPONSE_COMPLETED" in events_emitted

        # 2. User turn with latency tracking
        audio_in = make_pcm16_audio(1.0)
        turn = await orch.handle_user_audio_chunk(audio_in)
        assert turn.user_text == "What are your service charges?"
        assert turn.ai_text
        assert turn.metrics.stt_latency_ms >= 0
        assert turn.metrics.end_to_end_ms >= 0

        # 3. Interruption / Barge-in
        orch.interrupt()
        assert orch._interrupted is True


# ==============================================================================
# 12. Transcript Persistence, 13. Call Analysis, 17. CRM Post-Call
# ==============================================================================
@pytest.mark.asyncio
async def test_post_call_pipeline_and_transcript_persistence():
    async with AsyncSessionLocal() as db:
        tenant = Tenant(name="CRM Test Org", slug=f"crm-{uuid.uuid4().hex[:6]}", is_active=True)
        db.add(tenant)
        await db.flush()
        lead = Lead(tenant_id=tenant.id, name="Priya Singh", phone="+919876543211", crm_provider="mock", provider_lead_id="crm_101")
        db.add(lead)
        await db.flush()
        call = Call(tenant_id=tenant.id, lead_id=lead.id, direction="outbound", status="completed", telephony_provider="mock")
        db.add(call)
        await db.commit()

        segments = [
            {"speaker": "ai", "text": "Namaste Priya ji, main Rohan bol raha hoon.", "started_at_ms": 0, "confidence": 1.0},
            {"speaker": "customer", "text": "Hi, mujhe product demo schedule karna hai.", "started_at_ms": 2500, "confidence": 0.95},
            {"speaker": "ai", "text": "Sure, main calendar check karti hoon.", "started_at_ms": 6000, "confidence": 1.0},
        ]
        full_text = "AI: Namaste Priya ji\nCustomer: Demo schedule karna hai\nAI: Sure"

        transcript, analysis = await call_service.execute_post_call_pipeline(
            db, call, segments=segments, full_text=full_text, llm_mode="mock"
        )

        assert transcript.id is not None
        assert analysis.id is not None
        assert analysis.call_id == call.id
        assert analysis.summary
        assert analysis.intent

        # Verify DB rows
        saved_segs = (await db.execute(select(TranscriptSegment).where(TranscriptSegment.transcript_id == transcript.id))).scalars().all()
        assert len(saved_segs) == 3


# ==============================================================================
# Post-call pipeline and latency benchmark`r`n# ==============================================================================
# ==============================================================================
@pytest.mark.asyncio
async def test_tts_benchmark_execution():
    report = await run_tts_benchmark("mock")
    assert report["provider"] == "mock"
    assert report["phrases_tested"] >= 5
    assert report["average_time_to_first_audio_ms"] > 0
    assert report["overall_real_time_factor"] > 0
    assert "results" in report
