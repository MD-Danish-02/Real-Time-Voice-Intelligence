import io
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from tests.conftest import open_hours, synced_leads


async def _ctx(client, headers, enable=True):
    """Builds a real DB-backed call context: (db, tenant, rules, lead, state, call)."""
    from app.models.call import Call
    from app.models.lead import Lead, LeadCallState
    from app.models.tenant import Tenant, TenantBusinessRules
    await open_hours(client, headers)
    await synced_leads(client, headers)
    if enable:
        await client.put("/api/v1/tenants/business-rules", headers=headers, json={
            "meeting_booking_enabled": True, "whatsapp_enabled": True, "callback_enabled": True,
            "crm_auto_update_enabled": True})
    db = AsyncSessionLocal()
    lead = (await db.execute(select(Lead).where(Lead.name == "Rahul Sharma"))).scalar_one()
    tenant = (await db.execute(select(Tenant).where(Tenant.id == lead.tenant_id))).scalar_one()
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == tenant.id))).scalar_one()
    state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
    call = Call(tenant_id=tenant.id, lead_id=lead.id, direction="outbound", status="in_progress", telephony_provider="mock")
    db.add(call)
    await db.commit()
    return db, tenant, rules, lead, state, call


async def test_orchestrator_full_turn_with_tools_and_events(client, tenant_a):
    from app.providers.voice.llm.base import MockLLMProvider
    from app.providers.voice.stt.base import MockSTTProvider
    from app.providers.voice.tts.base import MockTTSProvider
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    from app.voice_pipeline.context_engine import build_call_context
    from app.voice_pipeline.orchestrator import VoiceCallOrchestrator
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        ctx = await build_call_context(db, tenant, rules, lead, state)
        assert ctx.lead["name"] == "Rahul Sharma" and "end_call" in ctx.available_actions
        events = []

        async def on_event(t, p):
            events.append(t)

        class MeetingSTT(MockSTTProvider):
            async def transcribe_chunk(self, audio_bytes, sample_rate=16000):
                r = await super().transcribe_chunk(audio_bytes, sample_rate)
                r.text = "Can we set up a demo meeting?"
                return r

        orch = VoiceCallOrchestrator(stt=MeetingSTT(), llm=MockLLMProvider(), tts=MockTTSProvider(),
                                     tool_executor=AgentToolExecutor(db, tenant.id, lead, state, rules, call.id),
                                     context=ctx.to_dict(), on_event=on_event)
        greeting = await orch.opening_greeting()
        assert greeting.audio_bytes
        turn = await orch.handle_user_audio_chunk(b"\x00\x00" * 160)
        assert "check_calendar" in turn.tool_calls_made and turn.audio is not None
        for e in ("SPEECH_STARTED", "SPEECH_ENDED", "TOOL_CALLED", "AI_RESPONSE_STARTED", "AI_RESPONSE_COMPLETED"):
            assert e in events, e
        assert "user:" in orch.full_transcript_text()


async def test_agent_tools_are_gated_by_tenant_rules(client, tenant_a):
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a, enable=False)
    async with db:
        ex = AgentToolExecutor(db, tenant.id, lead, state, rules, call.id)
        assert (await ex.execute("check_calendar", {}))["available"] is False
        assert (await ex.execute("send_whatsapp", {"message": "hi"}))["sent"] is False
        assert (await ex.execute("update_lead", {"status": "Hot"}))["skipped"] is True
        assert "error" in await ex.execute("drop_database", {})  # unknown tools are rejected, not executed


async def test_book_meeting_callback_and_whatsapp_persist(client, tenant_a, tenant_b):
    from app.models.scheduling import Callback, Meeting, WhatsAppMessage
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        ex = AgentToolExecutor(db, tenant.id, lead, state, rules, call.id)
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        assert (await ex.execute("book_meeting", {"start_iso": when}))["booked"] is True
        assert (await ex.execute("send_whatsapp", {"message": "Meeting confirmed"}))["sent"] is True
        cb = await ex.execute("schedule_callback", {"callback_at_iso": when, "reason": "busy now"})
        assert cb["scheduled"] is True
        await db.commit()
        meeting = (await db.execute(select(Meeting))).scalar_one()
        assert meeting.status == "booked"
        assert (meeting.tenant_id, meeting.lead_id, meeting.call_id) == (tenant.id, lead.id, call.id)
        assert (await db.execute(select(WhatsAppMessage))).scalar_one().status == "sent"
        assert (await db.execute(select(Callback))).scalar_one().status == "scheduled"
        assert state.callback_at is not None
    ms = (await client.get("/api/v1/meetings", headers=tenant_a)).json()
    assert len(ms) == 1 and ms[0]["join_url"]
    assert (await client.get("/api/v1/meetings", headers=tenant_b)).json() == []


async def test_plivo_live_meeting_check_book_commit_and_tenant_visibility(client, tenant_a, tenant_b):
    from app.api.v1.plivo import _book_plivo_meeting, _check_plivo_calendar
    from app.models.call import Call
    from app.models.scheduling import Meeting

    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        call.telephony_provider = "plivo"
        rules.meeting_booking_enabled = False
        await db.commit()

    local_day = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    disabled = await _check_plivo_calendar(str(call.id), day=local_day, duration_minutes=30)
    assert disabled["available"] is False
    async with db:
        rules.meeting_booking_enabled = True
        await db.commit()

    availability = await _check_plivo_calendar(str(call.id), day=local_day, duration_minutes=30)
    assert availability["available"] is True
    assert availability["timezone"] == rules.timezone
    assert availability["slots"]
    chosen = availability["slots"][0]["start"]

    booked = await _book_plivo_meeting(
        str(call.id), start_iso=chosen, duration_minutes=30, title="Live call demo",
    )
    assert booked["booked"] is True
    assert booked["join_url"]
    async with AsyncSessionLocal() as verify_db:
        meeting = (await verify_db.execute(
            select(Meeting).where(Meeting.id == uuid.UUID(booked["meeting_id"]))
        )).scalar_one()
        persisted_call = await verify_db.get(Call, call.id)
        assert meeting.status == "booked"
        assert (meeting.tenant_id, meeting.lead_id, meeting.call_id) == (tenant.id, lead.id, call.id)
        assert persisted_call is not None

    visible = (await client.get("/api/v1/meetings", headers=tenant_a)).json()
    assert any(item["id"] == booked["meeting_id"] and item["join_url"] == booked["join_url"] for item in visible)
    assert (await client.get("/api/v1/meetings", headers=tenant_b)).json() == []

    stale = await _book_plivo_meeting(
        str(call.id), start_iso=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        duration_minutes=30, title="Past slot",
    )
    assert stale["booked"] is False


def test_meeting_local_time_resolution_handles_timezone_and_rejects_dst_gaps_or_overlaps():
    from app.voice_pipeline.agent_tools import resolve_meeting_start

    converted = resolve_meeting_start("2027-01-12T10:00:00", "Asia/Kolkata")
    assert converted.isoformat() == "2027-01-12T04:30:00+00:00"
    assert resolve_meeting_start("2027-01-12T10:00:00+05:30", "Asia/Kolkata") == converted
    with pytest.raises(ValueError, match="ambiguous"):
        resolve_meeting_start("2026-11-01T01:30:00", "America/New_York")
    with pytest.raises(ValueError, match="does not exist"):
        resolve_meeting_start("2026-03-08T02:30:00", "America/New_York")


async def test_callback_blocks_calling_until_due_then_allows(client, tenant_a):
    from app.eligibility.engine import evaluate_eligibility
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        ex = AgentToolExecutor(db, tenant.id, lead, state, rules, call.id)
        due = datetime.now(timezone.utc) + timedelta(hours=2)
        await ex.execute("schedule_callback", {"callback_at_iso": due.isoformat()})
        state.calling_status = "callback_scheduled"
        r = evaluate_eligibility(tenant=tenant, rules=rules, lead=lead, call_state=state)
        assert r.reason == "CALLBACK_NOT_DUE"
        r = evaluate_eligibility(tenant=tenant, rules=rules, lead=lead, call_state=state, now_utc=due + timedelta(minutes=1))
        assert (r.eligible, r.reason) == (True, "CALLBACK_DUE")


async def test_crm_writeback_respects_setting_and_uses_provider(client, tenant_a):
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        ex = AgentToolExecutor(db, tenant.id, lead, state, rules, call.id)
        assert (await ex.execute("update_lead", {"status": "Interested", "note": "asked pricing"}))["updated"] is True
        assert lead.crm_status == "Interested"
        assert (await ex.execute("create_crm_activity", {"subject": "AI call"}))["logged"] is True


async def test_call_analysis_validated_and_persisted(client, tenant_a):
    from app.services.call_service import CallAnalysisSchema, analyze_call, save_transcript
    import pytest, pydantic
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        await save_transcript(db, call, [{"speaker": "customer", "text": "pricing?", "started_at_ms": 10, "confidence": 0.9},
                                         {"speaker": "ai", "text": "It's 4999.", "started_at_ms": 900}])
        a = await analyze_call(db, call, "customer: pricing?", "mock")
        assert a.intent == "pricing_inquiry" and a.follow_up_required is True
    with pytest.raises(pydantic.ValidationError):
        CallAnalysisSchema.model_validate({"confidence": "not-a-number"})
    d = (await client.get(f"/api/v1/calls/{call.id}", headers=tenant_a)).json()
    assert len(d["transcript_segments"]) == 2 and d["analysis"]["sentiment"] == "positive"
    assert d["id"] == str(call.id) and d["lead_name"] == lead.name
    assert [turn["speaker"] for turn in d["transcript_segments"]] == ["customer", "ai"]


async def test_call_transcript_is_scoped_to_selected_call_and_tenant(client, tenant_a, tenant_b):
    from app.models.call import Call
    from app.services.call_service import save_transcript

    db, tenant, _rules, lead, _state, call = await _ctx(client, tenant_a)
    async with db:
        other_call = Call(
            tenant_id=tenant.id, lead_id=lead.id, direction="outbound", status="completed",
            telephony_provider="mock",
        )
        db.add(other_call)
        await db.commit()
        await save_transcript(db, call, [
            {"speaker": "customer", "text": "Call one caller turn", "started_at_ms": 100},
            {"speaker": "ai", "text": "Call one agent turn", "started_at_ms": 200},
        ])
        await save_transcript(db, other_call, [
            {"speaker": "customer", "text": "Call two private turn", "started_at_ms": 100},
        ])

    response = await client.get(f"/api/v1/calls/{call.id}", headers=tenant_a)
    assert response.status_code == 200
    detail = response.json()
    assert detail["lead_name"] == lead.name
    assert [turn["text"] for turn in detail["transcript_segments"]] == [
        "Call one caller turn", "Call one agent turn",
    ]
    assert (await client.get(f"/api/v1/calls/{call.id}", headers=tenant_b)).status_code == 404


async def test_plivo_stream_checkpoint_persists_turns_and_links_canonical_transcript(client, tenant_a):
    from app.models.call import Call, CallEvent, Transcript, TranscriptSegment
    from app.api.v1.plivo import _persist_plivo_stream_transcript
    from app.services.call_service import save_transcript

    db, _tenant, _rules, _lead, _state, call = await _ctx(client, tenant_a, enable=False)
    call.telephony_provider = "plivo"
    await db.commit()
    await db.close()
    turns = [
        {"speaker": "customer", "text": "Namaste", "started_at_ms": 10, "ordinal": 0},
        {"speaker": "ai", "text": "How can I help?", "started_at_ms": 20, "ordinal": 1},
    ]

    await _persist_plivo_stream_transcript(str(call.id), turns)
    await _persist_plivo_stream_transcript(str(call.id), turns)

    async with AsyncSessionLocal() as verify_db:
        stored_call = await verify_db.get(Call, call.id)
        transcript = await verify_db.get(Transcript, stored_call.transcript_id)
        rows = (await verify_db.execute(
            select(TranscriptSegment).where(TranscriptSegment.transcript_id == transcript.id)
            .order_by(TranscriptSegment.started_at_ms)
        )).scalars().all()
        event = (await verify_db.execute(
            select(CallEvent).where(
                CallEvent.call_id == call.id,
                CallEvent.event_type == "PLIVO_STREAM_TRANSCRIPT",
            )
        )).scalars().one()
        assert stored_call.transcript_id == transcript.id
        assert transcript.full_text == "Namaste\nHow can I help?"
        assert [(row.speaker, row.text) for row in rows] == [
            ("customer", "Namaste"), ("ai", "How can I help?"),
        ]
        assert len(json.loads(event.payload_json)) == 2

        # The post-call worker's canonical save is an idempotent replacement,
        # so it retains the same transcript link instead of orphaning a second row.
        await save_transcript(verify_db, stored_call, turns)
        await verify_db.flush()
        transcripts = (await verify_db.execute(
            select(Transcript).where(Transcript.call_id == call.id)
        )).scalars().all()
        rewritten_rows = (await verify_db.execute(
            select(TranscriptSegment).where(TranscriptSegment.transcript_id == transcript.id)
        )).scalars().all()
        assert len(transcripts) == 1
        assert len(rewritten_rows) == 2
        assert stored_call.transcript_id == transcripts[0].id


async def test_plivo_empty_checkpoint_is_explicit_without_creating_transcript(client, tenant_a):
    from app.models.call import Call, CallEvent
    from app.api.v1.plivo import _persist_plivo_stream_transcript

    db, _tenant, _rules, _lead, _state, call = await _ctx(client, tenant_a, enable=False)
    call.telephony_provider = "plivo"
    await db.commit()
    await db.close()

    await _persist_plivo_stream_transcript(str(call.id), [])

    async with AsyncSessionLocal() as verify_db:
        stored_call = await verify_db.get(Call, call.id)
        event = (await verify_db.execute(
            select(CallEvent).where(
                CallEvent.call_id == call.id,
                CallEvent.event_type == "PLIVO_STREAM_TRANSCRIPT",
            )
        )).scalars().one()
        assert stored_call.transcript_id is None
        assert json.loads(event.payload_json) == []


async def test_analysis_falls_back_when_llm_returns_garbage(client, tenant_a):
    from app.providers.voice.llm import base as llm_base
    from app.services import call_service
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)

    class Bad(llm_base.MockLLMProvider):
        async def structured_completion(self, **kw):
            return {"confidence": "banana", "meeting_requested": "maybe?!"}
    orig = call_service.get_llm_provider
    call_service.get_llm_provider = lambda mode: Bad()
    try:
        async with db:
            a = await call_service.analyze_call(db, call, "x", "mock")
            assert a.confidence == 0.0 and "could not" in a.summary.lower()
    finally:
        call_service.get_llm_provider = orig


# ---------- security ----------
async def test_ssrf_blocked_for_private_and_bad_schemes(client, tenant_a):
    for url in ("http://127.0.0.1:8000/health", "http://localhost/", "http://169.254.169.254/latest/meta-data",
                "file:///etc/passwd", "ftp://example.com/x"):
        r = await client.post("/api/v1/knowledge/website", headers=tenant_a, json={"url": url})
        assert r.status_code == 200 and r.json()["status"] == "failed", url


async def test_upload_validation(client, tenant_a):
    ok = await client.post("/api/v1/knowledge/upload", headers=tenant_a,
                           files={"file": ("faq.txt", io.BytesIO(b"Our office opens at 9am. Support is free."), "text/plain")})
    assert ok.status_code == 200 and ok.json()["status"] == "processed"
    bad_ext = await client.post("/api/v1/knowledge/upload", headers=tenant_a,
                                files={"file": ("run.exe", io.BytesIO(b"MZ"), "application/octet-stream")})
    assert bad_ext.status_code == 415
    spoof = await client.post("/api/v1/knowledge/upload", headers=tenant_a,
                              files={"file": ("fake.pdf", io.BytesIO(b"<script>alert(1)</script>"), "application/pdf")})
    assert spoof.status_code == 415
    big = await client.post("/api/v1/knowledge/upload", headers=tenant_a,
                            files={"file": ("big.txt", io.BytesIO(b"a" * (10 * 1024 * 1024 + 5)), "text/plain")})
    assert big.status_code == 413
    traversal = await client.post("/api/v1/knowledge/upload", headers=tenant_a,
                                  files={"file": ("../../etc/passwd.txt", io.BytesIO(b"hello world"), "text/plain")})
    assert traversal.status_code == 200 and "/" not in traversal.json()["title"]


async def test_mock_crm_and_secrets_never_leak(client, tenant_a):
    await synced_leads(client, tenant_a)
    conns = (await client.get("/api/v1/crm/connections", headers=tenant_a)).json()
    blob = str(conns).lower()
    assert "token" not in blob and "secret" not in blob
    from sqlalchemy import create_engine, text
    from app.core.config import settings
    with create_engine(settings.DATABASE_URL).begin() as c:
        stored = c.execute(text("select encrypted_access_token from crm_connections")).scalar()
    assert stored and "mock-access-token" not in stored  # encrypted at rest


async def test_telephony_webhook_finalizes_and_rejects_mismatch(client, tenant_a):
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        call.provider_call_id = "sid-1"
        await db.commit()
    from app.core.signing import call_webhook_signature
    sig = call_webhook_signature(call.id)
    assert (await client.post(f"/api/v1/webhooks/telephony/mock/{call.id}", json={"Status": "completed"})).status_code == 401
    assert (await client.post(f"/api/v1/webhooks/telephony/mock/{call.id}?sig=forged", json={"Status": "completed"})).status_code == 401
    bad = await client.post(f"/api/v1/webhooks/telephony/mock/{call.id}?sig={sig}", json={"CallSid": "other", "Status": "completed"})
    assert bad.status_code == 400
    ok = await client.post(f"/api/v1/webhooks/telephony/mock/{call.id}?sig={sig}", json={"CallSid": "sid-1", "Status": "completed", "Duration": "42"})
    assert ok.status_code == 200
    d = (await client.get(f"/api/v1/calls/{call.id}", headers=tenant_a)).json()
    assert d["status"] == "completed" and d["duration_seconds"] == 42
    ov = (await client.get("/api/v1/analytics/overview", headers=tenant_a)).json()
    assert ov["calls"]["total"] == 1 and ov["calls"]["answered"] == 1 and ov["calls"]["average_duration_seconds"] == 42.0


async def test_analytics_empty_tenant_reports_zeros_not_fabricated(client, tenant_a):
    ov = (await client.get("/api/v1/analytics/overview", headers=tenant_a)).json()
    assert ov["calls"]["total"] == 0 and ov["calls"]["average_duration_seconds"] is None
    assert ov["leads"]["total"] == 0 and ov["crm_sync"]["last_sync_at"] is None
    st = (await client.get("/api/v1/tenants/ai-status", headers=tenant_a)).json()
    assert st["crm_connected"] is False and st["ai_ready"] is False


async def test_interruption_suppresses_ai_speech(client, tenant_a):
    from app.providers.voice.llm.base import MockLLMProvider
    from app.providers.voice.stt.base import MockSTTProvider
    from app.providers.voice.tts.base import MockTTSProvider
    from app.voice_pipeline.agent_tools import AgentToolExecutor
    from app.voice_pipeline.context_engine import build_call_context
    from app.voice_pipeline.orchestrator import VoiceCallOrchestrator
    db, tenant, rules, lead, state, call = await _ctx(client, tenant_a)
    async with db:
        ctx = await build_call_context(db, tenant, rules, lead, state)
        events = []

        async def on_event(t, p):
            events.append(t)
        orch = VoiceCallOrchestrator(stt=MockSTTProvider(), llm=MockLLMProvider(), tts=MockTTSProvider(),
                                     tool_executor=AgentToolExecutor(db, tenant.id, lead, state, rules, call.id),
                                     context=ctx.to_dict(), on_event=on_event)
        orch.interrupt()
        turn = await orch.handle_user_audio_chunk(b"\x00\x00" * 160)
        assert "USER_INTERRUPTED" in events and turn.audio is None


async def test_oauth_state_signed_and_callback_needs_no_bearer(client, tenant_a):
    import uuid
    from app.core.signing import make_oauth_state, read_oauth_state
    import pytest
    tid, uid = uuid.uuid4(), uuid.uuid4()
    st = make_oauth_state(tenant_id=tid, user_id=uid, provider="hubspot")
    assert read_oauth_state(st, provider="hubspot") == (tid, uid)
    with pytest.raises(ValueError):
        read_oauth_state(st, provider="zoho")            # state bound to the provider it was issued for
    with pytest.raises(ValueError):
        read_oauth_state(st + "x", provider="hubspot")   # forged
    r = await client.get("/api/v1/crm/oauth/hubspot/callback?code=abc&state=forged", follow_redirects=False)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_STATE"


async def test_security_headers_present(client):
    r = await client.get("/health")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
