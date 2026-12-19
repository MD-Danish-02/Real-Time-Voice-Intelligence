"""Tenant-scoped, consent-gated WhatsApp notification outbox."""
import json
import uuid
from datetime import timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.lead import Lead
from app.models.call import CallAnalysis
from app.models.scheduling import Meeting, WhatsAppMessage
from app.models.tenant import Tenant, TenantBusinessRules
from app.providers.whatsapp.base import configured_whatsapp_provider_name, whatsapp_provider_ready

logger = get_logger("services.whatsapp_notifications")


def lead_has_whatsapp_opt_in(lead: Lead) -> bool:
    """Only an explicit, persisted true opt-in is sufficient to send."""
    raw = getattr(lead, "custom_fields_json", None)
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        fields = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(fields, dict) and fields.get("whatsapp_opt_in") is True


def _template_for_event(event_type: str, provider_name: str) -> Optional[str]:
    if event_type == "interested":
        configured = settings.WHATSAPP_INTERESTED_TEMPLATE_NAME.strip()
        fallback = "interested_follow_up"
    elif event_type == "meeting_booked":
        configured = settings.WHATSAPP_MEETING_BOOKED_TEMPLATE_NAME.strip()
        fallback = "meeting_confirmation"
    else:
        return None
    # Meta requires an approved template for business-initiated messages.
    return configured or (fallback if provider_name == "mock" else None)


def should_notify_interested_outcome(analysis) -> bool:
    return bool(
        settings.WHATSAPP_NOTIFY_ON_INTERESTED
        and str(getattr(analysis, "lead_status", "") or "").strip().lower() == "interested"
    )


async def outbox_notification_is_still_eligible(db: AsyncSession, message: WhatsAppMessage,
                                               event_type: str) -> bool:
    """Revalidate consent, tenant setting, destination, and event before delivery."""
    rules = (await db.execute(select(TenantBusinessRules).where(
        TenantBusinessRules.tenant_id == message.tenant_id
    ))).scalar_one_or_none()
    if rules is None or not rules.whatsapp_enabled:
        return False
    lead = (await db.execute(select(Lead).where(
        Lead.id == message.lead_id, Lead.tenant_id == message.tenant_id
    ))).scalar_one_or_none()
    if (lead is None or not isinstance(lead.phone, str)
            or lead.phone.strip() != message.to_number or not lead_has_whatsapp_opt_in(lead)):
        return False
    if event_type == "interested":
        analysis = (await db.execute(select(CallAnalysis).where(
            CallAnalysis.call_id == message.call_id,
            CallAnalysis.tenant_id == message.tenant_id,
        ))).scalar_one_or_none()
        return should_notify_interested_outcome(analysis)
    if event_type == "meeting_booked":
        if not message.meeting_id:
            return False
        meeting = (await db.execute(select(Meeting).where(
            Meeting.id == message.meeting_id,
            Meeting.tenant_id == message.tenant_id,
            Meeting.lead_id == message.lead_id,
            Meeting.status == "booked",
        ))).scalar_one_or_none()
        return meeting is not None
    return False


def _meeting_local_time(meeting: Meeting, timezone_name: str) -> str:
    if meeting.scheduled_at is None:
        return ""
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, TypeError):
        zone = timezone.utc
    value = meeting.scheduled_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(zone).strftime("%d %b %Y, %I:%M %p %Z")


def _notification_parameters(event_type: str, tenant: Tenant, lead: Lead,
                              meeting: Optional[Meeting], timezone_name: str) -> list[str]:
    if event_type == "interested":
        return [lead.name or "", tenant.name]
    if meeting is None:
        return []
    return [
        lead.name or "", tenant.name, _meeting_local_time(meeting, timezone_name),
        str(meeting.duration_minutes), meeting.join_url or "",
    ]


async def enqueue_whatsapp_notification(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    lead_id: Optional[uuid.UUID],
    event_type: str,
    call_id: Optional[uuid.UUID] = None,
    meeting_id: Optional[uuid.UUID] = None,
) -> dict:
    """Persist one idempotent outbox item, then enqueue by its server-owned ID.

    Destination, tenant, lead, event details, and template arguments are loaded
    from persisted records; none are accepted from model/tool arguments.
    """
    if event_type == "interested" and not settings.WHATSAPP_NOTIFY_ON_INTERESTED:
        return {"queued": False, "reason": "event_disabled"}
    if event_type == "meeting_booked" and not settings.WHATSAPP_NOTIFY_ON_MEETING_BOOKED:
        return {"queued": False, "reason": "event_disabled"}
    if not lead_id:
        return {"queued": False, "reason": "lead_missing"}

    rules = (await db.execute(select(TenantBusinessRules).where(
        TenantBusinessRules.tenant_id == tenant_id
    ))).scalar_one_or_none()
    if rules is None or not rules.whatsapp_enabled:
        return {"queued": False, "reason": "tenant_disabled"}
    lead = (await db.execute(select(Lead).where(
        Lead.id == lead_id, Lead.tenant_id == tenant_id
    ))).scalar_one_or_none()
    if lead is None:
        return {"queued": False, "reason": "lead_unavailable"}
    if not isinstance(lead.phone, str) or not lead.phone.strip():
        return {"queued": False, "reason": "phone_missing"}
    if not lead_has_whatsapp_opt_in(lead):
        return {"queued": False, "reason": "opt_in_missing"}

    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        return {"queued": False, "reason": "tenant_unavailable"}
    meeting = None
    if event_type == "meeting_booked":
        if not meeting_id:
            return {"queued": False, "reason": "meeting_missing"}
        meeting = (await db.execute(select(Meeting).where(
            Meeting.id == meeting_id,
            Meeting.tenant_id == tenant_id,
            Meeting.lead_id == lead_id,
            Meeting.status == "booked",
        ))).scalar_one_or_none()
        if meeting is None:
            return {"queued": False, "reason": "meeting_not_booked"}

    provider_name = configured_whatsapp_provider_name()
    ready, readiness_reason = whatsapp_provider_ready(provider_name)
    template_name = _template_for_event(event_type, provider_name)
    if not ready:
        logger.info("whatsapp_notification_skipped", tenant_id=str(tenant_id), event_type=event_type,
                    reason=readiness_reason)
        return {"queued": False, "reason": readiness_reason}
    if not template_name:
        return {"queued": False, "reason": "approved_template_not_configured"}

    event_id = meeting_id if event_type == "meeting_booked" else call_id
    if event_id is None:
        return {"queued": False, "reason": "event_id_missing"}
    idempotency_key = f"{event_type}:{event_id}"
    existing = (await db.execute(select(WhatsAppMessage).where(
        WhatsAppMessage.tenant_id == tenant_id,
        WhatsAppMessage.idempotency_key == idempotency_key,
    ))).scalar_one_or_none()
    if existing is not None:
        if existing.status in {"queued", "failed"}:
            _dispatch(existing.id)
        return {"queued": existing.status == "queued", "duplicate": True,
                "message_id": str(existing.id), "status": existing.status}

    params = _notification_parameters(event_type, tenant, lead, meeting, rules.timezone)
    message = WhatsAppMessage(
        tenant_id=tenant_id,
        lead_id=lead.id,
        call_id=call_id,
        meeting_id=meeting_id,
        to_number=lead.phone.strip(),
        template_name=template_name,
        provider=provider_name,
        idempotency_key=idempotency_key,
        body=json.dumps({"event_type": event_type, "parameters": params}, ensure_ascii=False),
        status="queued",
    )
    db.add(message)
    try:
        await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = (await db.execute(select(WhatsAppMessage).where(
            WhatsAppMessage.tenant_id == tenant_id,
            WhatsAppMessage.idempotency_key == idempotency_key,
        ))).scalar_one_or_none()
        if existing is None:
            raise
        if existing.status in {"queued", "failed"}:
            _dispatch(existing.id)
        return {"queued": existing.status == "queued", "duplicate": True,
                "message_id": str(existing.id), "status": existing.status}

    # A broker outage must not undo the committed outbox record. Beat rescans queued rows.
    _dispatch(message.id)
    return {"queued": True, "duplicate": False, "message_id": str(message.id), "status": "queued"}


def _dispatch(message_id: uuid.UUID) -> None:
    try:
        from app.workers.tasks import dispatch_whatsapp_message
        dispatch_whatsapp_message.delay(str(message_id))
    except Exception as exc:
        logger.warning("whatsapp_notification_dispatch_deferred", message_id=str(message_id),
                       error_type=type(exc).__name__)
