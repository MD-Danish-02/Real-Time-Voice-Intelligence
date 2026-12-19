"""
Plivo webhook endpoints for answer_url (Plivo XML) and status callbacks.
"""
import hmac
import hashlib
import base64
import json
import uuid
import time as clock
import asyncio
import math
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings, voice_profile_for_tenant
from app.core.logging import get_logger
from app.core.signing import (
    call_webhook_signature,
    verify_call_webhook_signature,
    verify_plivo_signature,
    verify_plivo_websocket_signature,
)
from app.db.session import AsyncSessionLocal, get_async_db
from app.models.call import Call, CallAnalysis, CallEvent, Transcript, TranscriptSegment
from app.models.enums import CallDirection, CallStatus
from app.models.lead import Lead, LeadCallState
from app.models.inbound_number import InboundNumber
from app.models.scheduling import Callback, Meeting
from app.models.tenant import Tenant, TenantBusinessRules
from app.providers.calendar.base import get_calendar_provider
from app.services.integration_service import get_calendar_access_token
from app.services.knowledge_service import sanitized_exception_diagnostics
from app.voice_pipeline.agent_tools import resolve_meeting_start
from app.voice_pipeline.plivo_stream_security import get_plivo_stream_state
from app.providers.telephony.plivo import PlivoTelephonyProvider

logger = get_logger("plivo.webhooks")

router = APIRouter(prefix="/plivo", tags=["plivo"])


async def _retrieve_plivo_grounded_context(call: Any, call_id: str, query: str) -> dict:
    """Load optional call context and retrieve knowledge scoped to the call tenant."""
    started_at = clock.perf_counter()
    call_context: dict = {}

    def attr_or_key(source: Any, key: str) -> Any:
        if source is None:
            return None
        if isinstance(source, Mapping):
            return source.get(key)
        return getattr(source, key, None)

    tenant_id = attr_or_key(call, "tenant_id")
    lead_id = attr_or_key(call, "lead_id")
    query_text = query if isinstance(query, str) else str(query or "")
    lead_context_status = "not_linked" if not lead_id else "unavailable"
    if not tenant_id:
        logger.warning("plivo_grounding_call_context_invalid", call_id=call_id,
                       reason="tenant_id_unavailable", error_type="InvalidCallContext")
        return {"call_context": {}, "knowledge": [], "retrieval_status": "no_relevant_evidence",
                "lead_context_status": lead_context_status}

    def valid_hits(value: Any) -> list[dict]:
        if not isinstance(value, (list, tuple)):
            return []
        hits = []
        for item in value:
            if not isinstance(item, Mapping):
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            try:
                score = float(item.get("score", 0.0))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                continue
            hits.append(dict(item))
        return hits

    def scalar_or_none(result: Any) -> Any:
        scalar = getattr(result, "scalar_one_or_none", None)
        if not callable(scalar):
            raise TypeError("database result does not expose scalar_one_or_none()")
        return scalar()

    # Context is optional, static for the call, and isolated from retrieval.
    # Reuse a clean per-call cache when available so subsequent turns avoid
    # redundant database lookups; a failed lead lookup must never poison retrieval.
    cached_context = None if isinstance(call, Mapping) else getattr(call, "_cached_grounding_context", None)
    if isinstance(cached_context, dict):
        call_context = dict(cached_context.get("call_context") or {})
        lead_context_status = str(cached_context.get("lead_context_status") or lead_context_status)
    else:
        context_loaded_cleanly = False
        try:
            async with AsyncSessionLocal() as context_db:
                try:
                    tenant = scalar_or_none(await context_db.execute(
                        select(Tenant).where(Tenant.id == tenant_id)
                    ))
                    if tenant is not None:
                        company_name = attr_or_key(tenant, "name")
                        if isinstance(company_name, str) and company_name.strip():
                            call_context["company_name"] = company_name.strip()
                    rules = scalar_or_none(await context_db.execute(
                        select(TenantBusinessRules).where(
                            TenantBusinessRules.tenant_id == tenant_id
                        )
                    ))
                    if rules is not None:
                        timezone_name = attr_or_key(rules, "timezone")
                        if isinstance(timezone_name, str) and timezone_name.strip():
                            call_context["timezone"] = timezone_name.strip()
                    context_loaded_cleanly = True
                except Exception as exc:
                    logger.warning(
                        "plivo_grounding_tenant_context_failed",
                        call_id=call_id,
                        **sanitized_exception_diagnostics(exc),
                    )
                    try:
                        await context_db.rollback()
                    except Exception:
                        pass

                if lead_id:
                    try:
                        lead = scalar_or_none(await context_db.execute(
                            select(Lead).where(
                                Lead.id == lead_id,
                                Lead.tenant_id == tenant_id,
                            )
                        ))
                        lead_context_status = "available" if lead is not None else "not_found"
                        if lead is not None:
                            call_context["lead"] = {
                                "name": attr_or_key(lead, "name"),
                                "company": attr_or_key(lead, "company"),
                                "crm_status": attr_or_key(lead, "crm_status"),
                            }
                    except Exception as exc:
                        context_loaded_cleanly = False
                        lead_context_status = "failed"
                        logger.warning(
                            "plivo_grounding_lead_context_failed",
                            call_id=call_id,
                            **sanitized_exception_diagnostics(exc),
                        )
                        try:
                            await context_db.rollback()
                        except Exception:
                            pass
        except Exception as exc:
            lead_context_status = "failed" if lead_id else "not_linked"
            logger.warning(
                "plivo_grounding_context_session_failed",
                call_id=call_id,
                **sanitized_exception_diagnostics(exc),
            )
        if context_loaded_cleanly and isinstance(call, SimpleNamespace):
            call._cached_grounding_context = {
                "call_context": dict(call_context),
                "lead_context_status": lead_context_status,
            }

    logger.info("plivo_turn_kb_retrieval_started", call_id=call_id, monotonic_ns=__import__("time").monotonic_ns())
    try:
        from app.services.knowledge_service import (
            query_mentions_phonetic_identity,
            query_is_leadership_question,
            query_needs_tenant_identity_context,
            search_knowledge,
        )
        async with AsyncSessionLocal() as knowledge_db:
            company_name = str(call_context.get("company_name") or "").strip()
            leadership_query = query_is_leadership_question(query_text)
            retrieval_top_k = 10 if leadership_query else 5
            # A caller may say the tenant name in Hindi or Whisper may split it
            # into phonetic fragments. For direct founder/location questions,
            # also supply the already-resolved tenant identity even when the
            # caller says only "your company". This improves entity retrieval
            # without adding any company facts or widening tenant/status scope.
            identity_expanded = bool(
                company_name
                and company_name.casefold() not in query_text.casefold()
                and (
                    query_mentions_phonetic_identity(query_text, company_name)
                    or query_needs_tenant_identity_context(query_text)
                )
            )
            search_query = f"{company_name} {query_text}".strip() if identity_expanded else query_text
            knowledge = await search_knowledge(
                knowledge_db, tenant_id, search_query, top_k=retrieval_top_k
            )
            knowledge = valid_hits(knowledge)
            # A short or cross-script query can miss the tenant's own product
            # terminology. Only run the fallback query on a true miss or very
            # weak score, and only when the tenant name is not already present.
            max_score = max(
                (float(item.get("score", 0.0)) for item in knowledge), default=0.0
            )
            weak_hits = not knowledge or max_score < 0.30
            if (weak_hits and company_name and not identity_expanded
                    and company_name.casefold() not in query_text.casefold()):
                fallback = await search_knowledge(
                    knowledge_db, tenant_id,
                    f"{company_name} {query_text}".strip(), top_k=retrieval_top_k, similarity_threshold=0.30,
                )
                fallback = valid_hits(fallback)
                seen = {str(item.get("document_id")) + ":" + item.get("content", "") for item in knowledge}
                knowledge.extend(item for item in fallback
                                 if str(item.get("document_id")) + ":" + item.get("content", "") not in seen)
                knowledge = knowledge[:retrieval_top_k]
            elif not knowledge and "Follow-up question:" in query_text:
                latest_only = query_text.split("Follow-up question:", 1)[-1].strip()
                if latest_only and latest_only != query_text.strip():
                    knowledge = valid_hits(await search_knowledge(
                        knowledge_db, tenant_id, latest_only, top_k=5, similarity_threshold=0.30,
                    ))[:8]
    except Exception as exc:
        logger.warning(
            "plivo_knowledge_retrieval_failed",
            call_id=call_id,
            retrieval_stage="knowledge_search",
            **sanitized_exception_diagnostics(exc),
            retrieval_duration_ms=round((clock.perf_counter() - started_at) * 1000, 1),
            retrieved_chunk_count=0,
            source_ids=[],
        )
        # Let Groq classify this as an infrastructure failure and fail closed.
        raise

    knowledge = knowledge or []
    evidence_status = "relevant_evidence" if knowledge else "no_relevant_evidence"
    source_ids = list(dict.fromkeys(
        str(item.get("document_id")) for item in knowledge
        if item.get("document_id") is not None
    ))[:5]
    logger.info(
        "plivo_knowledge_retrieval_completed",
        call_id=call_id,
        evidence_status=evidence_status,
        lead_context_status=lead_context_status,
        retrieval_duration_ms=round((clock.perf_counter() - started_at) * 1000, 1),
        retrieved_chunk_count=len(knowledge),
        source_ids=source_ids,
    )
    return {
        "call_context": call_context,
        "knowledge": knowledge,
        "retrieval_status": evidence_status,
        "lead_context_status": lead_context_status,
    }

_STREAMABLE_CALL_STATUSES = frozenset(
    {
        CallStatus.DIALING.value,
        CallStatus.RINGING.value,
        CallStatus.IN_PROGRESS.value,
    }
)
PLIVO_POST_CALL_ENQUEUE_TTL_SECONDS = 24 * 60 * 60
_ACTIVE_PLIVO_TRANSCRIPT_CAPTURES: dict[str, Any] = {}


def _call_is_streamable(call: Call) -> bool:
    """Fail closed for terminal, queued, and unknown call states."""
    return getattr(call, "status", None) in _STREAMABLE_CALL_STATUSES


async def _persist_plivo_stream_transcript(call_id: str, segments: list[dict]) -> None:
    """Idempotently checkpoint stream turns and transcript rows, without logging text."""
    call_uuid = uuid.UUID(call_id)
    prepared = []
    for index, segment in enumerate(segments or []):
        if not isinstance(segment, dict):
            continue
        speaker = segment.get("speaker")
        text = segment.get("text")
        if speaker not in ("customer", "ai") or not isinstance(text, str) or not text.strip():
            continue
        item = dict(segment)
        item["text"] = text.strip()
        item["ordinal"] = max(0, int(item.get("ordinal", index)))
        item["started_at_ms"] = max(0, int(item.get("started_at_ms", 0)))
        prepared.append(item)

    last_error = None
    for attempt in range(3):
        try:
            async with AsyncSessionLocal() as db:
                call = (await db.execute(
                    select(Call).where(
                        Call.id == call_uuid,
                        Call.telephony_provider == "plivo",
                    ).with_for_update()
                )).scalar_one_or_none()
                if call is None:
                    logger.error("plivo_stream_transcript_call_missing", call_id=call_id)
                    return
                result = await db.execute(
                    select(CallEvent).where(
                        CallEvent.call_id == call_uuid,
                        CallEvent.event_type == "PLIVO_STREAM_TRANSCRIPT",
                    ).with_for_update()
                )
                event = result.scalars().first()
                if event is None:
                    event = CallEvent(
                        tenant_id=call.tenant_id,
                        call_id=call_uuid,
                        event_type="PLIVO_STREAM_TRANSCRIPT",
                        occurred_at=datetime.now(timezone.utc),
                        payload_json="[]",
                    )
                    db.add(event)
                    await db.flush()
                try:
                    existing = json.loads(event.payload_json or "[]")
                    if not isinstance(existing, list):
                        existing = []
                except (TypeError, json.JSONDecodeError):
                    existing = []
                by_ordinal = {
                    int(item.get("ordinal", index)): item
                    for index, item in enumerate(existing)
                    if isinstance(item, dict)
                }
                by_ordinal.update({item["ordinal"]: item for item in prepared})
                snapshot = [by_ordinal[key] for key in sorted(by_ordinal)]
                event.payload_json = json.dumps(snapshot, ensure_ascii=False)

                usable = [item for item in snapshot if item.get("speaker") in ("customer", "ai") and item.get("text", "").strip()]
                if usable:
                    transcript = None
                    if call.transcript_id:
                        transcript = await db.get(Transcript, call.transcript_id)
                    if transcript is None:
                        transcript = (await db.execute(
                            select(Transcript).where(Transcript.call_id == call_uuid).order_by(Transcript.created_at).limit(1)
                        )).scalars().first()
                    if transcript is None:
                        transcript = Transcript(tenant_id=call.tenant_id, call_id=call_uuid, full_text="")
                        db.add(transcript)
                        await db.flush()
                    call.transcript_id = transcript.id
                    for item in usable:
                        segment_id = uuid.uuid5(call_uuid, f"plivo-transcript-segment:{item['ordinal']}")
                        row = await db.get(TranscriptSegment, segment_id)
                        if row is None:
                            db.add(TranscriptSegment(
                                id=segment_id,
                                tenant_id=call.tenant_id,
                                transcript_id=transcript.id,
                                speaker=item["speaker"],
                                text=item["text"],
                                started_at_ms=item["started_at_ms"],
                            ))
                        else:
                            row.transcript_id = transcript.id
                            row.speaker = item["speaker"]
                            row.text = item["text"]
                            row.started_at_ms = item["started_at_ms"]
                    transcript.full_text = "\n".join(item["text"] for item in usable)
                await db.commit()
            return
        except Exception as exc:
            last_error = exc
            logger.warning(
                "plivo_stream_transcript_persist_retry",
                call_id=call_id,
                attempt=attempt + 1,
                error_type=type(exc).__name__,
            )
            if attempt < 2:
                await asyncio.sleep(0.05 * (attempt + 1))
    logger.error(
        "plivo_stream_transcript_persist_exhausted",
        call_id=call_id,
        error_type=type(last_error).__name__ if last_error else "UnknownError",
    )
    raise last_error


async def _enqueue_plivo_post_call_if_ready(call_id: str | uuid.UUID) -> bool:
    """Two-sided, idempotent trigger: enqueue only after completion and usable transcript commit."""
    call_uuid = uuid.UUID(str(call_id))
    async with AsyncSessionLocal() as db:
        call = (await db.execute(
            select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
        )).scalar_one_or_none()
        if call is None or call.status != CallStatus.COMPLETED.value:
            return False
        event = (await db.execute(
            select(CallEvent).where(
                CallEvent.call_id == call_uuid,
                CallEvent.event_type == "PLIVO_STREAM_TRANSCRIPT",
            ).order_by(CallEvent.created_at.desc()).limit(1)
        )).scalars().first()
        if event is None:
            logger.info("plivo_post_call_deferred_until_stream_cleanup", call_id=str(call_uuid))
            return False
        analysis = (await db.execute(
            select(CallAnalysis).where(CallAnalysis.call_id == call_uuid)
        )).scalar_one_or_none()
        if analysis is not None:
            return False
        try:
            segments = json.loads(event.payload_json or "[]")
        except (TypeError, json.JSONDecodeError):
            logger.error("plivo_post_call_transcript_invalid", call_id=str(call_uuid))
            return False
        usable_segments = [
            item for item in segments
            if isinstance(item, dict)
            and item.get("speaker") in ("ai", "customer")
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ] if isinstance(segments, list) else []
        if not usable_segments:
            logger.info("plivo_post_call_skipped_no_transcript", call_id=str(call_uuid))
            return False

    from app.core.redis import get_redis
    redis = get_redis()
    enqueue_key = f"voxai:plivo:post_call:enqueued:{call_uuid}"
    claimed = await redis.set(
        enqueue_key,
        "1",
        ex=PLIVO_POST_CALL_ENQUEUE_TTL_SECONDS,
        nx=True,
    )
    if not claimed:
        return False
    try:
        from app.workers.tasks import process_plivo_post_call_pipeline

        process_plivo_post_call_pipeline.delay(str(call_uuid))
    except Exception:
        await redis.delete(enqueue_key)
        raise
    logger.info("plivo_post_call_pipeline_enqueued", call_id=str(call_uuid))
    return True


async def _check_plivo_calendar(call_id: str, *, day: str, duration_minutes: int) -> dict:
    """Check only the active call's tenant calendar, using its local timezone."""
    tool_started = clock.perf_counter()
    logger.info("plivo_calendar_check_started", call_id=call_id, monotonic_ns=clock.monotonic_ns())
    try:
        duration_minutes = int(duration_minutes)
    except (TypeError, ValueError):
        return {"available": False, "reason": "unsupported meeting duration"}
    if duration_minutes not in {15, 30, 45, 60}:
        return {"available": False, "reason": "unsupported meeting duration"}
    try:
        call_uuid = uuid.UUID(call_id)
        requested_day = date.fromisoformat(day)
    except (ValueError, TypeError):
        return {"available": False, "reason": "invalid call or local date"}
    async with AsyncSessionLocal() as db:
        call = (await db.execute(select(Call).where(
            Call.id == call_uuid, Call.telephony_provider == "plivo"
        ))).scalar_one_or_none()
        if call is None or not _call_is_streamable(call) or call.lead_id is None:
            return {"available": False, "reason": "call is not eligible for meeting booking"}
        rules = (await db.execute(select(TenantBusinessRules).where(
            TenantBusinessRules.tenant_id == call.tenant_id
        ))).scalar_one_or_none()
        if rules is None or not rules.meeting_booking_enabled:
            return {"available": False, "reason": "meeting booking is disabled"}
        try:
            zone = ZoneInfo(rules.timezone)
            local_day = datetime.combine(requested_day, time.min, tzinfo=zone)
            provider_name = settings.CALENDAR_PROVIDER_MODE
            provider = get_calendar_provider(provider_name)
            token = await get_calendar_access_token(db, call.tenant_id) if provider_name == "google" else ""
            slots = await provider.check_availability(access_token=token, day=local_day, duration_minutes=duration_minutes)
        except Exception as exc:
            logger.warning("plivo_calendar_check_failed", call_id=call_id, error_type=type(exc).__name__)
            return {"available": False, "reason": "calendar availability is unavailable"}
        if not isinstance(slots, (list, tuple)):
            logger.warning("plivo_calendar_provider_result_invalid", call_id=call_id,
                           result_type=type(slots).__name__)
            return {"available": False, "reason": "calendar availability is unavailable"}
        now = datetime.now(timezone.utc)
        safe_slots = []
        for slot in slots:
            slot_start = getattr(slot, "start", None)
            slot_end = getattr(slot, "end", None)
            if not isinstance(slot_start, datetime) or not isinstance(slot_end, datetime):
                continue
            if slot_start.tzinfo is None or slot_end.tzinfo is None:
                continue
            start_utc = slot_start.astimezone(timezone.utc)
            if start_utc <= now:
                continue
            local_start = start_utc.astimezone(zone)
            wall_time = local_start.replace(tzinfo=None)
            first = wall_time.replace(tzinfo=zone, fold=0)
            second = wall_time.replace(tzinfo=zone, fold=1)
            if first.utcoffset() != second.utcoffset():
                # A caller cannot confirm which occurrence of a repeated wall
                # time they mean from a spoken local time alone.
                continue
            safe_slots.append({
                "start": start_utc.isoformat(),
                "end": slot_end.astimezone(timezone.utc).isoformat(),
            })
        logger.info("plivo_calendar_check_completed", call_id=call_id,
                    provider_duration_ms=round((clock.perf_counter()-tool_started)*1000, 1),
                    slot_count=len(safe_slots), monotonic_ns=clock.monotonic_ns())
        return {"available": True, "timezone": rules.timezone,
                "duration_minutes": duration_minutes, "slots": safe_slots}


async def _book_plivo_meeting(call_id: str, *, start_iso: str, duration_minutes: int, title: str) -> dict:
    """Book externally first, then durably commit a call/tenant/lead-scoped row."""
    tool_started = clock.perf_counter()
    if duration_minutes not in {15, 30, 45, 60} or not str(title or "").strip():
        return {"booked": False, "reason": "invalid meeting details"}
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return {"booked": False, "reason": "invalid call"}
    external_booking = None
    provider = None
    token = ""
    provider_name = settings.CALENDAR_PROVIDER_MODE
    async with AsyncSessionLocal() as db:
        try:
            call = (await db.execute(select(Call).where(
                Call.id == call_uuid, Call.telephony_provider == "plivo"
            ).with_for_update())).scalar_one_or_none()
            if call is None or not _call_is_streamable(call):
                return {"booked": False, "reason": "call is not eligible for meeting booking"}
            if call.lead_id is None:
                return {"booked": False, "reason": "meeting booking requires a tenant-matched caller lead"}
            lead = (await db.execute(select(Lead).where(
                Lead.id == call.lead_id, Lead.tenant_id == call.tenant_id
            ))).scalar_one_or_none()
            rules = (await db.execute(select(TenantBusinessRules).where(
                TenantBusinessRules.tenant_id == call.tenant_id
            ))).scalar_one_or_none()
            if lead is None or rules is None or not rules.meeting_booking_enabled:
                return {"booked": False, "reason": "lead or meeting booking is unavailable"}
            start = resolve_meeting_start(start_iso, rules.timezone)
            now = datetime.now(timezone.utc)
            if start <= now or start > now + timedelta(days=366):
                return {"booked": False, "reason": "meeting time must be within the next year"}
            provider = get_calendar_provider(provider_name)
            token = await get_calendar_access_token(db, call.tenant_id) if provider_name == "google" else ""
            from app.services.sales_email_notification_service import recipients_configured
            external_booking = await provider.book_meeting(
                access_token=token, title=title.strip()[:255], start=start,
                duration_minutes=duration_minutes, attendee_email=lead.email,
                attendee_emails=recipients_configured(),
            )
            meeting = Meeting(
                tenant_id=call.tenant_id, lead_id=lead.id, call_id=call.id, title=title.strip()[:255],
                scheduled_at=start, duration_minutes=duration_minutes, status="booked",
                calendar_provider=provider_name, external_event_id=external_booking.external_event_id,
                join_url=external_booking.join_url,
            )
            db.add(meeting)
            persistence_started = clock.perf_counter()
            await db.commit()
            logger.info("plivo_meeting_persistence_completed", call_id=call_id,
                        db_commit_ms=round((clock.perf_counter()-persistence_started)*1000, 1),
                        total_ms=round((clock.perf_counter()-tool_started)*1000, 1),
                        monotonic_ns=clock.monotonic_ns())
            try:
                from app.services.sales_email_notification_service import enqueue_meeting_booked
                email_result = await enqueue_meeting_booked(
                    db, tenant_id=call.tenant_id, meeting_id=meeting.id
                )
                logger.info("sales_email_meeting_booked_evaluated", call_id=call_id,
                            meeting_id=str(meeting.id), queued=bool(email_result.get("queued")),
                            reason=email_result.get("reason"))
            except Exception as email_exc:
                logger.warning("sales_email_meeting_booked_enqueue_failed", call_id=call_id,
                               meeting_id=str(meeting.id), error_type=type(email_exc).__name__)
            if settings.WHATSAPP_NOTIFY_ON_MEETING_BOOKED:
                try:
                    from app.services.whatsapp_notification_service import enqueue_whatsapp_notification
                    queued = await enqueue_whatsapp_notification(
                        db, tenant_id=call.tenant_id, lead_id=lead.id, call_id=call.id,
                        meeting_id=meeting.id, event_type="meeting_booked",
                    )
                    logger.info("whatsapp_meeting_notification_evaluated", call_id=call_id,
                                meeting_id=str(meeting.id), queued=bool(queued.get("queued")),
                                reason=queued.get("reason"))
                except Exception as notification_exc:
                    logger.warning("whatsapp_meeting_notification_enqueue_failed", call_id=call_id,
                                   meeting_id=str(meeting.id), error_type=type(notification_exc).__name__)
            return {"booked": True, "meeting_id": str(meeting.id), "start_iso": start.isoformat(),
                    "duration_minutes": duration_minutes, "join_url": external_booking.join_url}
        except Exception as exc:
            await db.rollback()
            if external_booking is not None and provider is not None:
                try:
                    await provider.cancel_meeting(access_token=token, external_event_id=external_booking.external_event_id)
                except Exception as cancel_exc:
                    logger.error("plivo_meeting_compensation_failed", call_id=call_id,
                                 error_type=type(cancel_exc).__name__)
            logger.error("plivo_meeting_booking_failed", call_id=call_id, error_type=type(exc).__name__)
            return {"booked": False, "reason": "calendar booking or local persistence failed"}


async def _schedule_plivo_callback(call_id: str, *, callback_at_iso: str, reason: str) -> dict:
    """Persist one validated, call-bound callback; reject ambiguous/invalid times safely."""
    tool_started = clock.perf_counter()
    try:
        requested_at = datetime.fromisoformat(callback_at_iso)
    except (TypeError, ValueError):
        return {"scheduled": False, "reason": "invalid callback time"}

    try:
        call_uuid = uuid.UUID(str(call_id))
    except (TypeError, ValueError, AttributeError):
        return {"scheduled": False, "reason": "invalid call"}
    async with AsyncSessionLocal() as db:
        current_call = (await db.execute(
            select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo").with_for_update()
        )).scalar_one_or_none()
        if current_call is None or not _call_is_streamable(current_call):
            return {"scheduled": False, "reason": "call is not eligible for callback scheduling"}
        if not current_call.lead_id:
            return {"scheduled": False, "reason": "callback scheduling requires a tenant-matched caller lead"}
        rules = (await db.execute(
            select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == current_call.tenant_id)
        )).scalar_one_or_none()
        call_state = (await db.execute(
            select(LeadCallState).where(LeadCallState.lead_id == current_call.lead_id).with_for_update()
        )).scalar_one_or_none()
        if rules is None or not rules.callback_enabled or call_state is None:
            return {"scheduled": False, "reason": "callbacks are unavailable"}
        try:
            if requested_at.tzinfo is None:
                requested_at = requested_at.replace(tzinfo=ZoneInfo(rules.timezone))
            requested_at = requested_at.astimezone(timezone.utc)
        except Exception:
            return {"scheduled": False, "reason": "invalid callback timezone"}
        now = datetime.now(timezone.utc)
        if requested_at <= now or requested_at > now + timedelta(days=366):
            return {"scheduled": False, "reason": "callback time must be within the next year"}

        existing = (await db.execute(
            select(Callback).where(
                Callback.call_id == current_call.id,
                Callback.status == "scheduled",
            ).limit(1)
        )).scalars().first()
        if existing is not None:
            return {"scheduled": True, "reason": "callback already scheduled"}
        db.add(Callback(
            tenant_id=current_call.tenant_id,
            lead_id=current_call.lead_id,
            call_id=current_call.id,
            callback_at=requested_at,
            timezone=rules.timezone,
            reason=reason[:255] if reason else None,
        ))
        call_state.callback_at = requested_at
        call_state.calling_status = "callback_scheduled"
        await db.commit()
        logger.info("plivo_callback_persistence_completed", call_id=call_id,
                    db_commit_ms=round((clock.perf_counter()-tool_started)*1000, 1),
                    monotonic_ns=clock.monotonic_ns())
        return {"scheduled": True}


async def _maintain_stream_claim(state, claim, stop_event: asyncio.Event) -> None:
    """Renew a call lease while its pipeline is active; fail closed if ownership is lost."""
    from app.voice_pipeline.plivo_stream_security import STREAM_CLAIM_RENEW_INTERVAL_SECONDS

    while True:
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=STREAM_CLAIM_RENEW_INTERVAL_SECONDS
            )
            return
        except asyncio.TimeoutError:
            if not await state.renew_claim(claim):
                raise RuntimeError("Plivo stream claim ownership was lost.")


async def _cleanup_plivo_stream(
    *, worker, runner_task, lease_task, lease_stop, state, claim, call_id: str
) -> None:
    """Attempt each cleanup independently; cleanup errors never replace pipeline errors."""
    try:
        if worker is not None:
            cancel_task = asyncio.create_task(worker.cancel(reason="plivo_stream_cleanup"))
            done, _ = await asyncio.wait({cancel_task}, timeout=5.0)
            if done:
                try:
                    cancel_task.result()
                except BaseException as exc:
                    logger.warning(
                        "plivo_stream_worker_cancel_failed",
                        call_id=call_id,
                        error_type=type(exc).__name__,
                    )
            else:
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
                logger.warning("plivo_stream_worker_cancel_timed_out", call_id=call_id)
    except BaseException as exc:  # cancellation must not skip runner/claim cleanup
        logger.warning(
            "plivo_stream_worker_cancel_failed",
            call_id=call_id,
            error_type=type(exc).__name__,
        )
    finally:
        try:
            if runner_task is not None and not runner_task.done():
                runner_task.cancel()
            if runner_task is not None:
                await asyncio.gather(runner_task, return_exceptions=True)
        except BaseException as exc:
            logger.warning(
                "plivo_stream_runner_cleanup_failed",
                call_id=call_id,
                error_type=type(exc).__name__,
            )
        finally:
            if lease_stop is not None:
                lease_stop.set()
            try:
                if lease_task is not None:
                    lease_task.cancel()
                    await asyncio.gather(lease_task, return_exceptions=True)
            except BaseException as exc:
                logger.warning(
                    "plivo_stream_lease_cleanup_failed",
                    call_id=call_id,
                    error_type=type(exc).__name__,
                )
            finally:
                if claim is not None and state is not None:
                    try:
                        released = await state.release_claim(claim)
                        logger.info("plivo_stream_claim_released", call_id=call_id, released=released)
                    except BaseException as exc:
                        logger.error(
                            "plivo_stream_claim_release_failed",
                            call_id=call_id,
                            error_type=type(exc).__name__,
                        )


def _safe_host_for_log(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = urlsplit(f"//{value}")
        hostname = parsed.hostname
        if not hostname:
            return "invalid"
        rendered_host = f"[{hostname}]" if ":" in hostname else hostname
        return f"{rendered_host}:{parsed.port}" if parsed.port else rendered_host
    except ValueError:
        return "invalid"


def _safe_url_for_log(value: str) -> str:
    """Keep URL structure for diagnosis while redacting every query value."""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or "invalid"
        rendered_host = f"[{hostname}]" if ":" in hostname else hostname
        netloc = f"{rendered_host}:{parsed.port}" if parsed.port else rendered_host
        redacted_query = urlencode(
            [(key, "[redacted]") for key, _ in parse_qsl(parsed.query, keep_blank_values=True)]
        )
        return urlunsplit((parsed.scheme, netloc, parsed.path, redacted_query, ""))
    except ValueError:
        return "<invalid-url>"


async def verify_plivo_request(request: Request) -> bool:
    """
    Verify Plivo webhook signature.
    
    Supports Plivo V3, V2 (with nonce), and V1 signatures across direct
    connections and SSL-terminating reverse proxies (e.g. Cloudflare / Nginx).
    """
    v3_nonce = request.headers.get("X-Plivo-Signature-V3-Nonce")
    v2_nonce = request.headers.get("X-Plivo-Signature-V2-Nonce")
    signature_headers = (
        ("v3", "X-Plivo-Signature-V3"),
        ("v3-ma", "X-Plivo-Signature-Ma-V3"),
        ("v2", "X-Plivo-Signature-V2"),
        ("v2-ma", "X-Plivo-Signature-Ma-V2"),
        ("v1", "X-Plivo-Signature"),
    )
    provided_signatures = [
        (version, value)
        for version, header in signature_headers
        if (value := request.headers.get(header))
    ]

    # Get form data if present
    form_data = {}
    form_parse_failed = False
    if "form" in (request.headers.get("content-type", "")):
        try:
            form = await request.form()
            form_data = dict(form)
        except Exception:
            form_parse_failed = True
            form_data = {}

    # Build candidate URLs for verification:
    # 1. Public URL reconstructed from standard reverse proxy headers
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    path = request.url.path
    query = f"?{request.url.query}" if request.url.query else ""
    public_url = f"{proto}://{host}{path}{query}"

    candidate_urls = [public_url, str(request.url)]
    if hasattr(settings, "BACKEND_URL") and settings.BACKEND_URL:
        candidate_urls.append(f"{settings.BACKEND_URL.rstrip('/')}{path}{query}")

    for header_version, signature_values in provided_signatures:
        version = header_version.split("-", 1)[0]
        nonce = v3_nonce if version == "v3" else v2_nonce if version == "v2" else None
        # Ma-V2/Ma-V3 use the main-account token. This deployment has only the
        # primary account configured, so its token serves both scopes unless an
        # explicit main-account token is provided for a subaccount deployment.
        auth_token = (
            (settings.PLIVO_MAIN_AUTH_TOKEN or settings.PLIVO_AUTH_TOKEN)
            if header_version.endswith("-ma")
            else settings.PLIVO_AUTH_TOKEN
        )
        if not auth_token:
            continue
        for candidate_url in candidate_urls:
            if verify_plivo_signature(
                auth_token=auth_token,
                url=candidate_url,
                post_params=form_data,
                signature=signature_values,
                nonce=nonce,
                version=version,
                method=request.method,
            ):
                return True

    safe_forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if safe_forwarded_proto not in ("http", "https"):
        safe_forwarded_proto = "other" if safe_forwarded_proto else None
    logger.warning(
        "plivo_signature_verification_failed",
        signature_versions=[version for version, _ in provided_signatures],
        method=request.method,
        candidate_urls=[_safe_url_for_log(url) for url in candidate_urls],
        forwarded_host=_safe_host_for_log(request.headers.get("x-forwarded-host")),
        forwarded_proto=safe_forwarded_proto,
        parameter_names=sorted(
            key for key in form_data if key.isascii() and key.replace("_", "").replace("-", "").isalnum()
        ),
        nonce_present=bool(v3_nonce or v2_nonce),
        form_parse_failed=form_parse_failed,
    )
    return False


def build_plivo_stream_websocket_url(call_id: uuid.UUID) -> str:
    """Build the signed, public WSS URL from the configured HTTPS backend origin."""
    parsed = urlsplit(settings.BACKEND_URL)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PLIVO streaming requires BACKEND_URL to be a public HTTPS origin.")
    origin = f"wss://{parsed.netloc}"
    path = f"{settings.API_V1_PREFIX.rstrip('/')}/plivo/stream/{call_id}"
    signature = call_webhook_signature(call_id)
    return f"{origin}{path}?sig={signature}"


def build_plivo_stream_answer_xml(call_id: uuid.UUID) -> str:
    """Return Plivo's bidirectional 8 kHz μ-law stream XML."""
    url = build_plivo_stream_websocket_url(call_id)
    root = ElementTree.Element("Response")
    stream = ElementTree.SubElement(
        root,
        "Stream",
        {
            "bidirectional": "true",
            "keepCallAlive": "true",
            "contentType": "audio/x-mulaw;rate=8000",
        },
    )
    stream.text = url
    return ElementTree.tostring(root, encoding="unicode", xml_declaration=True)


def _normalize_plivo_number(value: Any) -> Optional[str]:
    """Normalize provider phone formatting to the configured number spelling.

    Plivo supplies international destinations as E.164, but integrations and
    test/webhook proxies may omit the leading ``+``. A 11-15 digit value that
    does not start with ``0`` is already an international-format number; add
    only the E.164 marker, never infer or append a country code. Leading-zero
    national numbers remain unchanged because their country context is unknown.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    digits = "".join(character for character in raw if character.isdigit())
    if not 7 <= len(digits) <= 15:
        return None
    if raw.startswith("+") or (len(digits) >= 11 and not digits.startswith("0")):
        return "+" + digits
    return digits


async def _provision_inbound_call(db: AsyncSession, provider_payload: dict[str, Any]) -> Call:
    """Resolve a Plivo destination uniquely, then persist a tenant-bound lead and call."""
    to_number = _normalize_plivo_number(provider_payload.get("to_number"))
    from_number = _normalize_plivo_number(provider_payload.get("from_number"))
    provider_call_id = str(provider_payload.get("provider_call_id") or "").strip()
    if not to_number or not from_number or not provider_call_id:
        raise HTTPException(status_code=400, detail="Inbound call metadata is incomplete")

    mappings = (await db.execute(select(InboundNumber).where(
        InboundNumber.provider == "plivo",
        InboundNumber.number == to_number,
        InboundNumber.active.is_(True),
    ).with_for_update())).scalars().all()
    if not mappings:
        raise HTTPException(status_code=404, detail="Inbound destination is not configured")
    if len(mappings) != 1:
        logger.error("plivo_inbound_destination_ambiguous", match_count=len(mappings))
        raise HTTPException(status_code=409, detail="Inbound destination mapping is ambiguous")
    tenant_id = mappings[0].tenant_id

    existing = (await db.execute(select(Call).where(
        Call.telephony_provider == "plivo", Call.provider_call_id == provider_call_id,
    ).with_for_update())).scalar_one_or_none()
    if existing is not None:
        if existing.tenant_id != tenant_id or existing.direction != CallDirection.INBOUND.value:
            raise HTTPException(status_code=409, detail="Provider call is already mapped")
        return existing

    lead = (await db.execute(select(Lead).where(
        Lead.tenant_id == tenant_id,
        (Lead.normalized_phone == from_number) | (Lead.phone == from_number),
    ).with_for_update())).scalar_one_or_none()
    if lead is None:
        lead = Lead(
            tenant_id=tenant_id,
            crm_provider="inbound",
            provider_lead_id=None,
            phone=from_number,
            normalized_phone=from_number,
            source_metadata_json=json.dumps({"source": "plivo_inbound"}),
        )
        db.add(lead)
        await db.flush()
        db.add(LeadCallState(tenant_id=tenant_id, lead_id=lead.id))

    call = Call(
        tenant_id=tenant_id,
        lead_id=lead.id,
        direction=CallDirection.INBOUND.value,
        status=CallStatus.IN_PROGRESS.value,
        telephony_provider="plivo",
        provider_call_id=provider_call_id,
        from_number=from_number,
        to_number=to_number,
        started_at=datetime.now(timezone.utc),
        answered_at=datetime.now(timezone.utc),
    )
    db.add(call)
    await db.commit()
    await db.refresh(call)
    return call


@router.post("/inbound")
async def plivo_inbound_answer(request: Request, db: AsyncSession = Depends(get_async_db)):
    """Signed Plivo inbound answer URL: map destination, persist call, then start media."""
    if not await verify_plivo_request(request):
        raise HTTPException(status_code=401, detail="Invalid Plivo signature")
    if not settings.PLIVO_STREAMING_ENABLED:
        raise HTTPException(status_code=503, detail="Plivo streaming is unavailable")
    try:
        form = await request.form()
        provider = PlivoTelephonyProvider()
        parsed = provider.parse_inbound_webhook(
            headers={key.lower(): value for key, value in request.headers.items()},
            body=dict(form),
        )
        call = await _provision_inbound_call(db, parsed)
        state = get_plivo_stream_state()
        if not await state.bind_provider_call(
            provider_call_id=call.provider_call_id,
            request_uuid=call.provider_call_id,
            call_id=str(call.id),
        ):
            raise HTTPException(status_code=503, detail="Inbound stream mapping is unavailable")
        xml = build_plivo_stream_answer_xml(call.id)
        return Response(content=xml, media_type="application/xml")
    except HTTPException:
        raise
    except Exception as exc:
        await db.rollback()
        logger.error("plivo_inbound_provision_failed", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Inbound call setup is temporarily unavailable") from exc


@router.post("/inbound/status")
async def plivo_inbound_status_callback(request: Request, db: AsyncSession = Depends(get_async_db)):
    """Static Plivo application hangup URL; bind status only by signed CallUUID."""
    if not await verify_plivo_request(request):
        raise HTTPException(status_code=401, detail="Invalid Plivo signature")
    form = dict(await request.form())
    provider_call_id = str(form.get("CallUUID") or "").strip()
    if not provider_call_id:
        raise HTTPException(status_code=400, detail="Provider call ID is required")
    call = (await db.execute(select(Call).where(
        Call.telephony_provider == "plivo",
        Call.provider_call_id == provider_call_id,
        Call.direction == CallDirection.INBOUND.value,
    ).with_for_update())).scalar_one_or_none()
    if call is None:
        raise HTTPException(status_code=404, detail="Inbound call not found")
    raw_status = str(form.get("CallStatus") or "").lower()
    terminal = {"completed": "completed", "busy": "busy", "no-answer": "no_answer", "failed": "failed"}
    status = terminal.get(raw_status)
    if status is None:
        return {"ok": True}
    from app.services import call_service
    duration = form.get("Duration") or form.get("CallDuration")
    if call.status not in {CallStatus.COMPLETED.value, CallStatus.BUSY.value,
                           CallStatus.NO_ANSWER.value, CallStatus.FAILED.value,
                           CallStatus.CANCELED.value}:
        await call_service.finalize_call(
            db, call, status=status,
            duration_seconds=int(duration) if duration else None,
            end_reason=status,
        )
    else:
        await call_service.reconcile_terminal_call_state(db, call)
    await db.commit()
    active = _ACTIVE_PLIVO_TRANSCRIPT_CAPTURES.get(str(call.id))
    if active is not None:
        await _persist_plivo_stream_transcript(str(call.id), list(active))
    if status == CallStatus.COMPLETED.value:
        await _enqueue_plivo_post_call_if_ready(call.id)
    return {"ok": True}


def _plivo_websocket_signature_url(websocket: WebSocket) -> str:
    """Reconstruct the public HTTPS GET URI used to sign the WSS upgrade."""
    parsed = urlsplit(settings.BACKEND_URL)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Plivo WebSocket verification requires HTTPS BACKEND_URL.")
    raw_path = websocket.scope.get("raw_path")
    path = raw_path.decode("latin-1") if raw_path is not None else websocket.url.path
    raw_query = websocket.scope.get("query_string", b"").decode("latin-1")
    return urlunsplit(("https", parsed.netloc, path, raw_query, ""))


@router.api_route("/xml/{call_id}", methods=["GET", "POST"])
async def plivo_answer_xml(
    call_id: str,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Plivo answer_url endpoint for the Pipecat bidirectional stream path.
    """
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        logger.warning("plivo_invalid_call_id", call_id=call_id)
        raise HTTPException(status_code=400, detail="Invalid call ID")

    # Defense-in-depth: verify internal cryptographic HMAC token if present in query
    sig = request.query_params.get("sig")
    if sig and not verify_call_webhook_signature(call_uuid, sig):
        logger.warning("plivo_internal_signature_invalid", call_id=call_id)
        raise HTTPException(status_code=401, detail="Invalid call signature")

    # Verify Plivo provider signature
    if not await verify_plivo_request(request):
        logger.warning("plivo_signature_invalid", call_id=call_id)
        raise HTTPException(status_code=401, detail="Invalid Plivo signature")

    # Look up the call to get context
    call = await db.execute(
        select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
    )
    call = call.scalar_one_or_none()
    
    if not call:
        logger.warning("plivo_call_not_found", call_id=call_id)
        raise HTTPException(status_code=404, detail="Call not found")

    if not settings.PLIVO_STREAMING_ENABLED:
        logger.error("plivo_stream_answer_disabled", call_id=call_id)
        raise HTTPException(
            status_code=503,
            detail="Plivo Pipecat streaming is unavailable; no legacy fallback is permitted.",
        )

    try:
        form_data = await request.form() if "form" in request.headers.get("content-type", "") else {}
        provider_call_id = str(form_data.get("CallUUID") or "")
        request_uuid = str(form_data.get("RequestUUID") or "")
        if (
            not provider_call_id
            or not request_uuid
            or not call.provider_call_id
            or not hmac.compare_digest(request_uuid, call.provider_call_id)
        ):
            logger.warning("plivo_stream_answer_call_mapping_invalid", call_id=call_id)
            raise HTTPException(status_code=401, detail="Invalid provider call mapping")
        if not _call_is_streamable(call):
            logger.warning(
                "plivo_stream_answer_call_not_active",
                call_id=call_id,
                call_status=getattr(call, "status", None),
            )
            raise HTTPException(status_code=410, detail="Call is no longer active")
        state = get_plivo_stream_state()
        if not await state.bind_provider_call(
            provider_call_id=provider_call_id,
            request_uuid=request_uuid,
            call_id=str(call.id),
        ):
            logger.warning("plivo_stream_answer_call_mapping_conflict", call_id=call_id)
            raise HTTPException(status_code=409, detail="Provider call mapping conflict")
        xml = build_plivo_stream_answer_xml(call_uuid)
    except HTTPException:
        raise
    except ValueError as exc:
        logger.error("plivo_stream_answer_not_configured", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Secure Plivo streaming is not configured") from exc
    except Exception as exc:
        logger.error("plivo_stream_mapping_store_unavailable", call_id=call_id, error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Stream replay protection is unavailable") from exc
    logger.info("plivo_stream_xml_generated", call_id=call_id, audio_format="mulaw", sample_rate=8000)
    return Response(content=xml, media_type="application/xml")


@router.websocket("/stream/{call_id}")
async def plivo_audio_stream(websocket: WebSocket, call_id: str) -> None:
    """Serve a Plivo bidirectional stream using Pipecat's FastAPI transport."""
    if not settings.PLIVO_STREAMING_ENABLED:
        await websocket.close(code=1013, reason="Plivo streaming is disabled")
        return

    state = None
    claim = None
    stream_id = None
    try:
        call_uuid = uuid.UUID(call_id)
        internal_sig = websocket.query_params.get("sig", "")
        if not verify_call_webhook_signature(call_uuid, internal_sig):
            await websocket.close(code=1008, reason="Invalid stream authorization")
            return

        signature_url = _plivo_websocket_signature_url(websocket)
        signature_valid = verify_plivo_websocket_signature(
            settings.PLIVO_AUTH_TOKEN,
            signature_url,
            websocket.headers,
            main_account_auth_token=settings.PLIVO_MAIN_AUTH_TOKEN or None,
        )

        v3_signature = websocket.headers.get("X-Plivo-Signature-V3", "")
        ma_v3_signature = websocket.headers.get("X-Plivo-Signature-Ma-V3", "")
        nonce = websocket.headers.get("X-Plivo-Signature-V3-Nonce")
        provider_headers_absent = not v3_signature and not ma_v3_signature and not nonce
        app_env = settings.APP_ENV.strip().lower()
        allow_development_internal_auth = (
            settings.PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT
            and settings.ENV.strip().lower() == "development"
            and app_env in ("", "development")
            and provider_headers_absent
        )

        if not signature_valid and not allow_development_internal_auth:
            signature_versions = [
                version
                for version, header in (
                    ("v3", "X-Plivo-Signature-V3"),
                    ("ma-v3", "X-Plivo-Signature-Ma-V3"),
                )
                if websocket.headers.get(header)
            ]
            forwarded_proto = websocket.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
            if forwarded_proto not in ("http", "https"):
                forwarded_proto = "other" if forwarded_proto else None
            rejection_reason = (
                "missing_nonce" if not nonce else
                "missing_signature_headers" if not signature_versions else
                "signature_mismatch"
            )
            mismatch_diagnostics = {}
            if rejection_reason == "signature_mismatch":
                parsed_signature_url = urlsplit(signature_url)
                query_pairs = parse_qsl(parsed_signature_url.query, keep_blank_values=True)
                raw_query_keys = [key for key, _value in query_pairs]
                safe_query_keys = sorted(
                    {
                        key[:64]
                        for key in raw_query_keys
                        if key
                        and key.isascii()
                        and all(char.isalnum() or char in "_.-" for char in key)
                    }
                )
                mismatch_diagnostics = {
                    "has_query_string": bool(parsed_signature_url.query),
                    "has_sig_param": "sig" in raw_query_keys,
                    "query_param_keys": safe_query_keys,
                    "reconstructed_scheme": parsed_signature_url.scheme,
                    "reconstructed_host": _safe_host_for_log(parsed_signature_url.netloc),
                    "reconstructed_path": "".join(
                        char for char in parsed_signature_url.path if char.isprintable()
                    )[:512],
                    "v3_header_present": bool(v3_signature),
                    "ma_v3_header_present": bool(ma_v3_signature),
                }
            logger.warning(
                "plivo_stream_signature_invalid",
                call_id=call_id,
                verification_stage="plivo_v3_websocket_header",
                rejection_reason=rejection_reason,
                signature_versions=signature_versions,
                signature_candidate_counts={
                    "v3": len([item for item in v3_signature.split(",") if item.strip()]),
                    "ma_v3": len([item for item in ma_v3_signature.split(",") if item.strip()]),
                },
                associated_auth_token_present=bool(settings.PLIVO_AUTH_TOKEN),
                main_auth_token_present=bool(settings.PLIVO_MAIN_AUTH_TOKEN),
                main_token_uses_associated_token_fallback=not bool(settings.PLIVO_MAIN_AUTH_TOKEN),
                canonical_url=_safe_url_for_log(signature_url),
                request_host=_safe_host_for_log(websocket.headers.get("host")),
                forwarded_host=_safe_host_for_log(websocket.headers.get("x-forwarded-host")),
                forwarded_proto=forwarded_proto,
                nonce_present=bool(nonce),
                **mismatch_diagnostics,
            )
            await websocket.close(code=1008, reason="Invalid Plivo signature")
            return

        if allow_development_internal_auth:
            # The URL HMAC was validated above. This is an explicit local-dev
            # authentication mode for clients that omit Plivo V3 headers; it
            # is never allowed in staging/production or when partial provider
            # signature headers are present.
            logger.warning(
                "plivo_stream_development_internal_auth_used",
                call_id=call_id,
                provider_signature_headers_present=False,
            )

        state = get_plivo_stream_state()
        if not allow_development_internal_auth:
            if not nonce:
                await websocket.close(code=1008, reason="Missing Plivo signature nonce")
                return
            if not await state.consume_nonce(nonce):
                logger.warning("plivo_stream_nonce_replayed", call_id=call_id)
                await websocket.close(code=1008, reason="Replayed Plivo signature nonce")
                return
    except (ValueError, TypeError):
        await websocket.close(code=1008, reason="Invalid stream authorization")
        return
    except Exception as exc:
        logger.error("plivo_stream_security_store_unavailable", call_id=call_id, error_type=type(exc).__name__)
        await websocket.close(code=1013, reason="Stream security is unavailable")
        return

    await websocket.accept()
    worker = None
    runner_task = None
    lease_task = None
    lease_stop = None
    transcript_capture = None
    try:
        start_event = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
        from app.voice_pipeline.plivo_stream import normalize_lead_name, validate_start_event

        provider_call_id, stream_id = validate_start_event(start_event)
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
            )
            call = result.scalar_one_or_none()
            tenant_name = None
            lead_name = None
            tenant_id = getattr(call, "tenant_id", None) if call is not None else None
            if tenant_id is not None:
                tenant = (await db.execute(
                    select(Tenant).where(Tenant.id == tenant_id)
                )).scalar_one_or_none()
                tenant_name = getattr(tenant, "name", None) if tenant is not None else None
                initial_lead_id = getattr(call, "lead_id", None)
                if initial_lead_id is not None:
                    try:
                        lead_name = normalize_lead_name((await db.execute(
                            select(Lead.name).where(
                                Lead.id == initial_lead_id,
                                Lead.tenant_id == tenant_id,
                            )
                        )).scalar_one_or_none())
                    except Exception as exc:
                        # Personalization is optional; an unavailable name
                        # must not prevent an otherwise valid stream from starting.
                        logger.warning(
                            "plivo_stream_greeting_lead_lookup_failed",
                            call_id=call_id,
                            error_type=type(exc).__name__,
                        )
                        await db.rollback()
            voice_profile = voice_profile_for_tenant(tenant_id, tenant_name)
        if call is None:
            await websocket.close(code=1008, reason="Unknown call")
            return
        if not _call_is_streamable(call):
            logger.warning(
                "plivo_stream_call_not_active",
                call_id=call_id,
                call_status=getattr(call, "status", None),
            )
            await websocket.close(code=1008, reason="Call is no longer active")
            return
        if not await state.verify_provider_call(
            provider_call_id=provider_call_id,
            request_uuid=call.provider_call_id,
            call_id=str(call.id),
        ):
            logger.warning("plivo_stream_provider_call_id_invalid", call_id=call_id)
            await websocket.close(code=1008, reason="Provider call ID mismatch")
            return
        claim = await state.claim_call(str(call.id))
        if claim is None:
            logger.warning("plivo_stream_duplicate_call_connection", call_id=call_id)
            await websocket.close(code=1008, reason="A stream is already active for this call")
            return

        # Re-read after acquiring the lease to close the common race where the
        # provider hangup callback completes between the first read and claim.
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
            )
            call = result.scalar_one_or_none()
        if call is None or not _call_is_streamable(call):
            logger.warning(
                "plivo_stream_call_ended_during_startup",
                call_id=call_id,
                call_status=getattr(call, "status", None) if call is not None else None,
            )
            await websocket.close(code=1008, reason="Call is no longer active")
            return
        if not await state.verify_provider_call(
            provider_call_id=provider_call_id,
            request_uuid=call.provider_call_id,
            call_id=str(call.id),
        ):
            logger.warning("plivo_stream_provider_call_mapping_changed", call_id=call_id)
            await websocket.close(code=1008, reason="Provider call mapping changed")
            return

        # A verified media stream proves the call is answered even when Plivo
        # sends no intermediate status callback. Never revive a terminal call.
        async with AsyncSessionLocal() as status_db:
            await status_db.execute(update(Call).where(
                Call.id == call_uuid,
                Call.telephony_provider == "plivo",
                Call.status.in_([CallStatus.QUEUED.value, CallStatus.DIALING.value, CallStatus.RINGING.value]),
            ).values(status=CallStatus.IN_PROGRESS.value))
            await status_db.commit()

        lease_stop = asyncio.Event()
        lease_task = asyncio.create_task(_maintain_stream_claim(state, claim, lease_stop))

        from pipecat.pipeline.worker import PipelineParams, PipelineWorker
        from pipecat.workers.runner import WorkerRunner
        from pipecat.frames.frames import TTSSpeakFrame
        from pipecat.transports.websocket.fastapi import (
            FastAPIWebsocketParams,
            FastAPIWebsocketTransport,
        )
        from pipecat.serializers.plivo import PlivoFrameSerializer
        from app.voice_pipeline.plivo_stream import (
            PIPELINE_SAMPLE_RATE,
            VoxAIPlivoFrameSerializer,
            build_plivo_pipeline,
            greeting_for_language,
        )

        async def schedule_callback_action(*, callback_at_iso: str, reason: str) -> dict:
            return await _schedule_plivo_callback(
                call_id,
                callback_at_iso=callback_at_iso,
                reason=reason,
            )

        async def check_calendar_action(*, day: str, duration_minutes: int) -> dict:
            return await _check_plivo_calendar(call_id, day=day, duration_minutes=duration_minutes)

        async def book_meeting_action(*, start_iso: str, duration_minutes: int, title: str) -> dict:
            return await _book_plivo_meeting(
                call_id, start_iso=start_iso, duration_minutes=duration_minutes, title=title,
            )

        async def request_provider_hangup(reason: str) -> None:
            async with AsyncSessionLocal() as db:
                current_call = (await db.execute(
                    select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
                )).scalar_one_or_none()
                provider_call_uuid = current_call.provider_call_id if current_call else None
                still_active = current_call is not None and _call_is_streamable(current_call)
            if not provider_call_uuid or not still_active:
                logger.info(
                    "plivo_call_hangup_skipped_not_active",
                    call_id=call_id,
                    stream_id=stream_id,
                    reason=reason,
                )
                return
            from app.providers.telephony.factory import get_telephony_provider

            await get_telephony_provider("plivo").hangup(provider_call_id=provider_call_uuid)

        # Bind a plain snapshot before entering long-lived streaming turns so
        # grounding retrieval never depends on a detached ORM instance state.
        grounded_call_snapshot = SimpleNamespace(
            id=getattr(call, "id", call_uuid),
            tenant_id=getattr(call, "tenant_id", None),
            lead_id=getattr(call, "lead_id", None),
        )

        async def retrieve_grounded_context(query: str) -> dict:
            return await _retrieve_plivo_grounded_context(grounded_call_snapshot, call_id, query)

        from app.voice_pipeline.plivo_stream import initial_call_language
        language = initial_call_language(getattr(call, "direction", "outbound"), settings.PIPER_DEFAULT_LANG)
        if language not in ("hi", "en"):
            raise RuntimeError("PIPER_DEFAULT_LANG must be either hi or en.")
        if not getattr(websocket.app.state, "piper_ready", False):
            raise RuntimeError("Piper voices have not completed startup warmup.")
        piper_voices = getattr(websocket.app.state, "piper_voices", None)
        if not isinstance(piper_voices, dict) or not piper_voices.get("hi") or not piper_voices.get("en"):
            raise RuntimeError("Preloaded Piper voices are unavailable.")
        serializer = VoxAIPlivoFrameSerializer(
            stream_id=stream_id,
            call_id=provider_call_id,
            params=PlivoFrameSerializer.InputParams(
                plivo_sample_rate=8000,
                sample_rate=PIPELINE_SAMPLE_RATE,
                auto_hang_up=False,
            ),
        )
        transport = FastAPIWebsocketTransport(
            websocket,
            params=FastAPIWebsocketParams(
                serializer=serializer,
                audio_in_enabled=True,
                audio_in_sample_rate=PIPELINE_SAMPLE_RATE,
                audio_out_enabled=True,
                audio_out_sample_rate=PIPELINE_SAMPLE_RATE,
                add_wav_header=False,
            ),
        )
        stream_tenant_id = grounded_call_snapshot.tenant_id

        async def call_still_active() -> bool:
            # Used only on a turn failure, never on the hot audio path. A
            # verified terminal callback can precede delayed socket cleanup.
            async with AsyncSessionLocal() as db:
                current = (await db.execute(select(Call).where(
                    Call.id == call_uuid, Call.tenant_id == stream_tenant_id,
                ))).scalar_one_or_none()
                return current is not None and _call_is_streamable(current)

        pipeline, _, llm_service, tts_service, transcript_capture = build_plivo_pipeline(
            transport,
            call_id=call_id,
            piper_voices=piper_voices,
            language=language,
            agent_name=voice_profile["agent_name"],
            agent_gender=voice_profile["gender"],
            company_name=voice_profile["company_name"],
            spoken_company_name=voice_profile["spoken_company_name"],
            lead_name=lead_name,
            direction=getattr(call, "direction", "outbound"),
            schedule_callback_handler=schedule_callback_action,
            check_calendar_handler=check_calendar_action,
            book_meeting_handler=book_meeting_action,
            hangup_handler=request_provider_hangup,
            grounding_provider=retrieve_grounded_context,
            transcript_persistor=lambda turns: _persist_plivo_stream_transcript(call_id, turns),
            audio_serializer=serializer,
            call_active_handler=call_still_active,
        )
        # The registry lets a verified terminal callback flush a final in-memory
        # snapshot on this worker without cancelling or closing the WebSocket.
        _ACTIVE_PLIVO_TRANSCRIPT_CAPTURES[call_id] = transcript_capture.segments
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(
                audio_in_sample_rate=PIPELINE_SAMPLE_RATE,
                audio_out_sample_rate=PIPELINE_SAMPLE_RATE,
            ),
            conversation_id=call_id,
            cancel_on_idle_timeout=False,
            idle_timeout_secs=60.0,
        )
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(worker)
        runner_task = asyncio.create_task(runner.run())
        logger.info(
            "plivo_stream_started",
            call_id=call_id,
            stream_id=stream_id,
            sample_rate=8000,
            encoding="audio/x-mulaw",
        )
        greeting = greeting_for_language(
            language,
            agent_name=voice_profile["agent_name"],
            company_name=voice_profile["company_name"],
            spoken_company_name=voice_profile["spoken_company_name"],
            gender=voice_profile["gender"],
            lead_name=lead_name,
            direction=getattr(call, "direction", "outbound"),
        )
        record_greeting = getattr(llm_service, "record_initial_greeting", None)
        if callable(record_greeting):
            record_greeting(greeting)
        from app.voice_pipeline.plivo_stream import get_cached_greeting_audio
        cached_greeting = get_cached_greeting_audio(
            text=greeting,
            voice=(settings.PIPER_HINDI_VOICE if language in ("hi", "hinglish") else settings.PIPER_ENGLISH_VOICE),
            language=language,
        )
        protected_seconds = (
            len(cached_greeting) / (PIPELINE_SAMPLE_RATE * 2) + 0.25
            if cached_greeting
            else max(1.0, min(8.0, len(greeting.split()) / 3.0))
        )
        tts_service.protect_initial_greeting(protected_seconds)
        await worker.queue_frame(TTSSpeakFrame(greeting, append_to_context=False))
        done, _ = await asyncio.wait(
            {runner_task, lease_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if lease_task in done:
            await lease_task
            raise RuntimeError("Plivo stream claim renewal stopped unexpectedly.")
        await runner_task
        logger.info("plivo_stream_worker_completed", call_id=call_id, stream_id=stream_id)
    except WebSocketDisconnect as exc:
        logger.info(
            "plivo_stream_disconnected",
            call_id=call_id,
            stream_id=stream_id,
            websocket_close_code=getattr(exc, "code", None),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        adapter_stage = getattr(exc, "stage", None)
        if adapter_stage:
            logger.error(
                "plivo_stream_adapter_initialization_failed",
                call_id=call_id,
                stage=adapter_stage,
                reason=getattr(exc, "reason", "initialization failed"),
                error_type=getattr(exc, "error_type", type(exc).__name__),
            )
        else:
            logger.error(
                "plivo_stream_failed",
                call_id=call_id,
                stream_id=stream_id,
                error_type=type(exc).__name__,
            )
        try:
            await websocket.close(code=1011, reason="Stream processing failed")
        except Exception:
            pass
    finally:
        cleanup_task = asyncio.create_task(
            _cleanup_plivo_stream(
                worker=worker,
                runner_task=runner_task,
                lease_task=lease_task,
                lease_stop=lease_stop,
                state=state,
                claim=claim,
                call_id=call_id,
            )
        )
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # Finish cleanup despite caller cancellation, then preserve cancellation.
            await asyncio.gather(cleanup_task, return_exceptions=True)
            raise
        except BaseException as exc:
            logger.error(
                "plivo_stream_cleanup_failed",
                call_id=call_id,
                error_type=type(exc).__name__,
            )
        logger.info("plivo_stream_cleanup_completed", call_id=call_id, stream_id=stream_id)
        if transcript_capture is not None:
            try:
                await _persist_plivo_stream_transcript(call_id, transcript_capture.segments)
            except Exception as exc:
                logger.error(
                    "plivo_stream_transcript_persist_failed",
                    call_id=call_id,
                    stream_id=stream_id,
                    error_type=type(exc).__name__,
                )
            else:
                logger.info(
                    "plivo_stream_transcript_persisted",
                    call_id=call_id,
                    stream_id=stream_id,
                    segment_count=len(transcript_capture.segments),
                )
                try:
                    await _enqueue_plivo_post_call_if_ready(call_id)
                except Exception as exc:
                    logger.error(
                        "plivo_post_call_pipeline_enqueue_failed",
                        call_id=call_id,
                        stream_id=stream_id,
                        error_type=type(exc).__name__,
                    )
            finally:
                if _ACTIVE_PLIVO_TRANSCRIPT_CAPTURES.get(call_id) is transcript_capture.segments:
                    _ACTIVE_PLIVO_TRANSCRIPT_CAPTURES.pop(call_id, None)


@router.post("/status/{call_id}")
async def plivo_status_callback(
    call_id: str,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Plivo status callback (hangup_url).
    
    Plivo POSTs here when call status changes (completed, failed, etc.).
    """
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid call ID")

    # Defense-in-depth: verify internal cryptographic HMAC token if present in query
    sig = request.query_params.get("sig")
    if sig and not verify_call_webhook_signature(call_uuid, sig):
        logger.warning("plivo_status_internal_signature_invalid", call_id=call_id)
        raise HTTPException(status_code=401, detail="Invalid call signature")

    # Verify Plivo signature
    if not await verify_plivo_request(request):
        logger.warning("plivo_status_signature_invalid", call_id=call_id)
        raise HTTPException(status_code=401, detail="Invalid Plivo signature")

    call = await db.execute(
        select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo")
    )
    call = call.scalar_one_or_none()
    if call is None:
        raise HTTPException(status_code=404, detail="Call not found")

    # Get form data
    form_data = dict(await request.form()) if "form" in (request.headers.get("content-type", "")) else {}
    
    status_map = {
        "completed": "completed", "busy": "busy", "no-answer": "no_answer", "failed": "failed",
        "in-progress": "in_progress", "ringing": "ringing"
    }
    raw_status = str(form_data.get("CallStatus") or "").lower()
    status = status_map.get(raw_status)
    logger.info(
        "plivo_status_callback_received",
        call_id=call_id,
        provider_status=raw_status or "unknown",
        mapped_status=status or "unmapped",
    )
    
    if status in ("completed", "busy", "no_answer", "failed"):
        dur = form_data.get("Duration") or form_data.get("CallDuration")
        from app.services import call_service
        if call.status not in (
            CallStatus.COMPLETED.value,
            CallStatus.BUSY.value,
            CallStatus.NO_ANSWER.value,
            CallStatus.FAILED.value,
            CallStatus.CANCELED.value,
        ):
            await call_service.finalize_call(
                db, call, status=status,
                duration_seconds=int(dur) if dur else None,
                end_reason=status,
            )
        else:
            # A previous path may have made the Call terminal without updating
            # its LeadCallState. Reconcile that projection on duplicate callbacks.
            await call_service.reconcile_terminal_call_state(db, call)
        await db.commit()
        # A terminal callback flushes captured turns but never signals the live
        # stream owner to stop. Incremental writes normally make this a no-op;
        # it closes the small race between frame capture and database commit.
        if status in ("completed", "busy", "no_answer", "failed"):
            active_snapshot = _ACTIVE_PLIVO_TRANSCRIPT_CAPTURES.get(call_id)
            if active_snapshot is not None:
                try:
                    await _persist_plivo_stream_transcript(call_id, list(active_snapshot))
                except Exception as exc:
                    logger.error(
                        "plivo_terminal_transcript_flush_failed",
                        call_id=call_id,
                        error_type=type(exc).__name__,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail="Call transcript checkpoint is temporarily unavailable.",
                    ) from exc

        if status == "completed":
            try:
                # Incremental checkpoints are durable before this idempotent trigger.
                await _enqueue_plivo_post_call_if_ready(call.id)
            except Exception as exc:
                logger.error(
                    "plivo_post_call_pipeline_enqueue_failed",
                    call_id=call_id,
                    error_type=type(exc).__name__,
                )
                raise HTTPException(
                    status_code=503,
                    detail="Post-call processing is temporarily unavailable.",
                ) from exc
    elif status and _call_is_streamable(call):
        if call.status == CallStatus.IN_PROGRESS.value and status == CallStatus.RINGING.value:
            logger.info("plivo_late_ringing_status_ignored", call_id=call_id)
            return {"ok": True}
        call.status = status
        await db.commit()
    
    return {"ok": True}
