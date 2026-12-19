"""Vobiz call persistence. Terminal state must come from the provider, not a socket close."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import select
from app.db.session import AsyncSessionLocal
from app.models.call import Call, Transcript, TranscriptSegment

TERMINAL = frozenset({"completed", "failed", "busy", "no_answer", "canceled"})
ACTIVE = frozenset({"queued", "dialing", "ringing", "in_progress"})


async def load_call(db, call_id, *, lock=False):
    query = select(Call).where(Call.id == uuid.UUID(str(call_id)), Call.telephony_provider == "vobiz")
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


async def persist_turns(call_id, turns):
    """Idempotent turn checkpoints, independent of WebSocket cleanup."""
    async with AsyncSessionLocal() as db:
        call = await load_call(db, call_id, lock=True)
        if call is None:
            raise RuntimeError("Vobiz checkpoint call is unavailable")
        transcript = (await db.execute(select(Transcript).where(
            Transcript.call_id == call.id, Transcript.tenant_id == call.tenant_id,
        ).limit(1))).scalar_one_or_none()
        if transcript is None:
            transcript = Transcript(tenant_id=call.tenant_id, call_id=call.id, full_text="")
            db.add(transcript)
            await db.flush()
        for turn in turns:
            if turn.get("speaker") not in {"ai", "customer"} or not str(turn.get("text", "")).strip():
                continue
            segment_id = uuid.uuid5(call.id, f"vobiz-turn:{int(turn['ordinal'])}")
            existing = await db.get(TranscriptSegment, segment_id)
            if existing is None:
                db.add(TranscriptSegment(id=segment_id, tenant_id=call.tenant_id,
                    transcript_id=transcript.id, speaker=turn["speaker"], text=turn["text"],
                    started_at_ms=int(turn.get("started_at_ms", 0))))
        await db.flush()
        segments = (await db.execute(select(TranscriptSegment).where(
            TranscriptSegment.transcript_id == transcript.id,
            TranscriptSegment.tenant_id == call.tenant_id,
        ).order_by(TranscriptSegment.started_at_ms, TranscriptSegment.created_at))).scalars().all()
        transcript.full_text = "\n".join(f"{s.speaker}: {s.text}" for s in segments)
        call.transcript_id = transcript.id
        await db.commit()


async def apply_status(db, call, status, duration=None):
    from app.services.call_service import reconcile_terminal_call_state
    if call.status not in TERMINAL:
        if status in TERMINAL or (status in ACTIVE and not (call.status == "in_progress" and status != "in_progress")):
            call.status = status
        if status == "in_progress":
            call.answered_at = call.answered_at or datetime.now(timezone.utc)
        if status in TERMINAL:
            call.ended_at = call.ended_at or datetime.now(timezone.utc)
            if duration is not None:
                call.duration_seconds = max(0, int(duration))
    if call.status in TERMINAL:
        await reconcile_terminal_call_state(db, call)
    await db.commit()


async def reconcile_vobiz_call(db, call, *, provider=None):
    from app.providers.telephony.factory import get_telephony_provider
    if call.status in TERMINAL:
        await apply_status(db, call, call.status)
        return "terminal"
    # An ambiguous submission is never retried or unlocked on a timer.
    if not call.provider_call_id:
        return "ambiguous"
    provider = provider or get_telephony_provider("vobiz")
    result = await provider.get_call(provider_call_id=call.provider_call_id)
    fresh = await load_call(db, call.id, lock=True)
    if fresh is None:
        return "unknown"
    await apply_status(db, fresh, result.status, result.duration_seconds)
    return "terminal" if fresh.status in TERMINAL else "active" if result.status in ACTIVE else "unknown"
