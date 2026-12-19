"""Recoverable Vobiz reconciliation and post-call work, independent of Plivo."""
import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
import structlog
from app.workers.celery_app import celery_app
from app.db.session import AsyncSessionLocal
from app.models.call import Call, CallAnalysis, Transcript, TranscriptSegment
from app.services.vobiz_call_service import ACTIVE, TERMINAL, load_call, reconcile_vobiz_call

logger = structlog.get_logger(__name__)


@celery_app.task(bind=True, max_retries=5, soft_time_limit=240, time_limit=270)
def process_vobiz_post_call(self, call_id):
    async def go():
        from app.services.call_service import execute_post_call_pipeline
        from app.core.redis import get_redis
        import uuid
        redis, owner = get_redis(), str(uuid.uuid4())
        key = f"vobiz:post-call:{call_id}"
        if not await redis.set(key, owner, nx=True, ex=300):
            return "busy"
        try:
            async with AsyncSessionLocal() as db:
                call = await load_call(db, call_id)
                if call is None or call.status not in TERMINAL:
                    return "not_terminal"
                transcript = (await db.execute(select(Transcript).where(
                    Transcript.call_id == call.id, Transcript.tenant_id == call.tenant_id,
                ).limit(1))).scalar_one_or_none()
                if transcript is None or not transcript.full_text:
                    return "no_speech_yet"
                rows = (await db.execute(select(TranscriptSegment).where(
                    TranscriptSegment.transcript_id == transcript.id, TranscriptSegment.tenant_id == call.tenant_id,
                ).order_by(TranscriptSegment.started_at_ms))).scalars().all()
                turns = [{"speaker":s.speaker, "text":s.text, "started_at_ms":s.started_at_ms} for s in rows]
                _, analysis = await execute_post_call_pipeline(db, call, turns, full_text=transcript.full_text, llm_mode="groq")
                await db.commit()
                if analysis.lead_status == "interested" and call.lead_id:
                    from app.services.sales_email_notification_service import enqueue_interested
                    await enqueue_interested(db, tenant_id=call.tenant_id, lead_id=call.lead_id, call_id=call.id)
                return "processed"
        finally:
            await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, key, owner)
    try:
        return asyncio.run(go())
    except Exception as exc:
        logger.warning("vobiz_post_call_failed", call_id=call_id, error_class=type(exc).__name__)
        raise self.retry(exc=RuntimeError("Vobiz post-call processing failed"), countdown=30)


@celery_app.task
def reconcile_vobiz_calls():
    async def go():
        async with AsyncSessionLocal() as db:
            calls = (await db.execute(select(Call).where(
                Call.telephony_provider == "vobiz", Call.status.in_(ACTIVE),
                Call.created_at < datetime.now(timezone.utc)-timedelta(minutes=2),
            ).order_by(Call.created_at).limit(50))).scalars().all()
            for call in calls:
                try:
                    await reconcile_vobiz_call(db, call)
                except Exception as exc:
                    await db.rollback()
                    logger.warning("vobiz_reconciliation_failed", error_class=type(exc).__name__)
            pending = (await db.execute(select(Call.id).outerjoin(CallAnalysis, CallAnalysis.call_id == Call.id).where(
                Call.telephony_provider == "vobiz", Call.status.in_(TERMINAL),
                Call.transcript_id.is_not(None), CallAnalysis.id.is_(None),
            ).order_by(Call.created_at).limit(50))).scalars().all()
            for call_id in pending:
                process_vobiz_post_call.delay(str(call_id))
    return asyncio.run(go())
