"""SMTP sales alerts with a tenant-scoped idempotent outbox."""
from datetime import timezone
from email.message import EmailMessage
import smtplib
import ssl
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.call import CallAnalysis
from app.models.lead import Lead
from app.models.scheduling import Meeting, SalesEmailNotification
from app.models.tenant import Tenant, TenantBusinessRules

logger = get_logger("sales_email")


def recipients_configured() -> list[str]:
    return list(dict.fromkeys(addr.strip() for addr in settings.SALES_EMAIL_RECIPIENTS.split(",") if addr.strip()))


def smtp_ready() -> bool:
    return bool(settings.SMTP_HOST.strip() and settings.SMTP_FROM_EMAIL.strip())


def _format_time(value, zone_name: str) -> str:
    if value is None:
        return "Not specified"
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, TypeError):
        zone = timezone.utc
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(zone).strftime("%A, %d %B %Y at %I:%M %p %Z")


def build_interested_email(*, tenant_name: str, lead: Lead, call_id, analysis: CallAnalysis) -> tuple[str, str]:
    subject = f"{settings.SALES_EMAIL_SUBJECT_PREFIX}: {settings.SALES_EMAIL_INTERESTED_SUBJECT}"
    lines = [f"Hi team, {lead.name or 'A lead'} from {lead.company or tenant_name} sounded interested.", "",
             f"They showed {analysis.interest_level or 'interest'} in {analysis.intent or 'learning more'}.",
             analysis.summary or "There is no call summary available yet.", "",
             f"Reach them at {lead.phone or 'the phone number on file'}"
             + (f" or {lead.email}" if lead.email else "") + ".",
             "Please follow up soon to learn more about their needs and agree on a next step."]
    return subject[:255], "\n".join(lines)


def build_meeting_booked_email(*, tenant_name: str, lead: Lead, meeting: Meeting, timezone_name: str) -> tuple[str, str]:
    subject = f"{settings.SALES_EMAIL_SUBJECT_PREFIX}: {settings.SALES_EMAIL_MEETING_BOOKED_SUBJECT}"
    lines = [f"Hi team, {meeting.title} is booked for {lead.name or 'a lead'}.", "",
             f"When: {_format_time(meeting.scheduled_at, timezone_name)} ({timezone_name})",
             f"Length: {meeting.duration_minutes} minutes",
             f"Meet link: {meeting.join_url or 'The calendar invite has the joining details.'}",
             f"Calendar: {meeting.calendar_provider or 'Not specified'}",
             f"Contact: {lead.name or 'Unknown'} — {lead.phone or 'no phone on file'}"
             + (f", {lead.email}" if lead.email else "")
             + (f" ({lead.company})" if lead.company else ""),
             "Please take a look and follow up if anything else is needed."]
    return subject[:255], "\n".join(lines)


def _send_smtp(recipients: list[str], subject: str, body: str) -> None:
    if not smtp_ready():
        raise RuntimeError("SMTP is not configured")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_FROM_EMAIL
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=settings.SMTP_TIMEOUT_SECONDS) as smtp:
        if settings.SMTP_USE_STARTTLS:
            smtp.starttls(context=ssl.create_default_context())
        if settings.SMTP_USERNAME:
            smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        smtp.send_message(msg)


async def enqueue_interested(db: AsyncSession, *, tenant_id, lead_id, call_id) -> dict:
    if not settings.SALES_EMAIL_NOTIFICATIONS_ENABLED:
        return {"queued": False, "reason": "disabled"}
    recipients = recipients_configured()
    if not recipients or not smtp_ready():
        return {"queued": False, "reason": "recipient_or_smtp_missing"}
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id, Lead.tenant_id == tenant_id))).scalar_one_or_none()
    analysis = (await db.execute(select(CallAnalysis).where(CallAnalysis.call_id == call_id,
        CallAnalysis.tenant_id == tenant_id, CallAnalysis.lead_status == "interested"))).scalar_one_or_none()
    if not tenant or not lead or not analysis:
        return {"queued": False, "reason": "interested_event_unavailable"}
    subject, body = build_interested_email(tenant_name=tenant.name, lead=lead, call_id=call_id, analysis=analysis)
    return await _enqueue(db, tenant_id=tenant_id, lead_id=lead_id, call_id=call_id, event_type="interested",
                          idempotency_key=f"interested:{call_id}", recipients=recipients, subject=subject, body=body)


async def enqueue_meeting_booked(db: AsyncSession, *, tenant_id, meeting_id) -> dict:
    if not settings.SALES_EMAIL_NOTIFICATIONS_ENABLED:
        return {"queued": False, "reason": "disabled"}
    recipients = recipients_configured()
    if not recipients or not smtp_ready():
        return {"queued": False, "reason": "recipient_or_smtp_missing"}
    meeting = (await db.execute(select(Meeting).where(Meeting.id == meeting_id, Meeting.tenant_id == tenant_id,
        Meeting.status == "booked"))).scalar_one_or_none()
    if not meeting:
        return {"queued": False, "reason": "booked_meeting_unavailable"}
    lead = (await db.execute(select(Lead).where(Lead.id == meeting.lead_id, Lead.tenant_id == tenant_id))).scalar_one_or_none()
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == tenant_id))).scalar_one_or_none()
    if not lead or not tenant:
        return {"queued": False, "reason": "meeting_context_unavailable"}
    subject, body = build_meeting_booked_email(tenant_name=tenant.name, lead=lead, meeting=meeting,
                                               timezone_name=rules.timezone if rules else "UTC")
    return await _enqueue(db, tenant_id=tenant_id, lead_id=lead.id, call_id=meeting.call_id, meeting_id=meeting.id,
                          event_type="meeting_booked", idempotency_key=f"meeting_booked:{meeting.id}",
                          recipients=recipients, subject=subject, body=body)


async def _enqueue(db: AsyncSession, **values) -> dict:
    key = values["idempotency_key"]
    old = (await db.execute(select(SalesEmailNotification).where(SalesEmailNotification.tenant_id == values["tenant_id"],
        SalesEmailNotification.idempotency_key == key))).scalar_one_or_none()
    if old:
        if old.status in {"queued", "failed"}:
            _dispatch(old.id)
        return {"queued": old.status == "queued", "duplicate": True, "notification_id": str(old.id)}
    row_values = {**values, "recipients": ", ".join(values["recipients"]), "status": "queued"}
    row = SalesEmailNotification(**row_values)
    db.add(row)
    try:
        await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"queued": False, "duplicate": True}
    _dispatch(row.id)
    return {"queued": True, "duplicate": False, "notification_id": str(row.id)}


def _dispatch(notification_id) -> None:
    try:
        from app.workers.tasks import dispatch_sales_email_notification
        dispatch_sales_email_notification.delay(str(notification_id))
    except Exception as exc:
        logger.warning("sales_email_dispatch_deferred", notification_id=str(notification_id), error_type=type(exc).__name__)
