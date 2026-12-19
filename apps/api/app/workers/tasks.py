"""
Celery tasks. Tasks are thin: each opens a DB session and calls into the
service layer. Long-running work (CRM sync, dialing) never runs in HTTP
handlers. Sync tasks run the async services via asyncio.run.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.workers.celery_app import celery_app

logger = get_logger("workers.tasks")
CALL_JOB_LOCK_LEASE_SECONDS = 600
DIAL_REQUEST_STARTED = "dial_request_started"


@celery_app.task(bind=True, max_retries=5, name="app.workers.tasks.dispatch_sales_email_notification")
def dispatch_sales_email_notification(self, notification_id: str):
    async def go():
        from app.models.scheduling import SalesEmailNotification
        from app.services.sales_email_notification_service import _send_smtp
        async with AsyncSessionLocal() as db:
            try:
                row_id = uuid.UUID(notification_id)
            except (ValueError, TypeError):
                return "invalid_notification_id"
            row = (await db.execute(select(SalesEmailNotification).where(
                SalesEmailNotification.id == row_id
            ).with_for_update())).scalar_one_or_none()
            if row is None or row.status == "sent":
                return "already_sent_or_missing"
            try:
                row.attempts += 1
                _send_smtp([address.strip() for address in row.recipients.split(",") if address.strip()],
                           row.subject, row.body)
                row.status = "sent"
                row.error = None
                await db.commit()
                return "sent"
            except Exception as exc:
                await db.rollback()
                fresh = (await db.execute(select(SalesEmailNotification).where(
                    SalesEmailNotification.id == row_id
                ).with_for_update())).scalar_one_or_none()
                if fresh:
                    fresh.attempts += 1
                    fresh.status = "failed"
                    fresh.error = type(exc).__name__[:120]
                    await db.commit()
                raise RuntimeError(f"Sales email delivery failed ({type(exc).__name__}).") from None
    try:
        return _run(go())
    except Exception as exc:
        logger.warning("sales_email_delivery_failed", notification_id=notification_id, error_type=type(exc).__name__)
        if self.request.retries >= self.max_retries:
            raise
        raise self.retry(exc=RuntimeError(f"Sales email retry ({type(exc).__name__})."),
                         countdown=min(5 * (2 ** self.request.retries), 300)) from None


@celery_app.task(name="app.workers.tasks.dispatch_queued_sales_email_notifications")
def dispatch_queued_sales_email_notifications():
    async def go():
        from app.models.scheduling import SalesEmailNotification
        async with AsyncSessionLocal() as db:
            ids = (await db.execute(select(SalesEmailNotification.id).where(
                SalesEmailNotification.status == "queued"
            ).order_by(SalesEmailNotification.created_at.asc()).limit(100))).scalars().all()
            for notification_id in ids:
                try:
                    dispatch_sales_email_notification.delay(str(notification_id))
                except Exception as exc:
                    logger.warning("sales_email_dispatch_deferred", notification_id=str(notification_id),
                                   error_type=type(exc).__name__)
            return len(ids)
    return _run(go())


@celery_app.task(bind=True, max_retries=5, name="app.workers.tasks.dispatch_whatsapp_message")
def dispatch_whatsapp_message(self, message_id: str):
    """Send one committed outbox row; row locking serializes concurrent retries."""
    async def go():
        import json
        from app.models.scheduling import WhatsAppMessage
        from app.providers.whatsapp.base import (
            WhatsAppProviderError, get_whatsapp_provider, whatsapp_provider_ready,
        )

        async with AsyncSessionLocal() as db:
            try:
                message_uuid = uuid.UUID(message_id)
            except (TypeError, ValueError):
                return "invalid_message_id"
            message = (await db.execute(select(WhatsAppMessage).where(
                WhatsAppMessage.id == message_uuid
            ).with_for_update())).scalar_one_or_none()
            if message is None:
                return "message_not_found"
            if message.status in {"sent", "delivered", "read"}:
                return "already_sent"
            from app.services.whatsapp_notification_service import outbox_notification_is_still_eligible
            details = json.loads(message.body or "{}")
            event_type = details.get("event_type") if isinstance(details, dict) else None
            if not await outbox_notification_is_still_eligible(db, message, event_type):
                message.status = "failed"
                message.error = "eligibility_or_consent_changed"
                await db.commit()
                return "notification_no_longer_eligible"
            ready, reason = whatsapp_provider_ready(message.provider)
            if not ready:
                message.status = "failed"
                message.error = reason
                await db.commit()
                return "provider_not_ready"
            try:
                parameters = details.get("parameters", []) if isinstance(details, dict) else []
                if not isinstance(parameters, list) or any(not isinstance(item, str) for item in parameters):
                    raise ValueError("invalid template parameters")
                provider = get_whatsapp_provider(message.provider)
                result = await provider.send_template(
                    to_number=message.to_number,
                    template_name=message.template_name or "",
                    language=settings.WHATSAPP_TEMPLATE_LANGUAGE,
                    parameters=parameters,
                )
                message.provider_message_id = result.provider_message_id
                message.status = result.status
                message.error = None
                await db.commit()
                logger.info("whatsapp_notification_sent", message_id=message_id,
                            tenant_id=str(message.tenant_id), provider=message.provider)
                return "sent"
            except Exception as exc:
                await db.rollback()
                # Persist a sanitized failure marker, never provider response bodies or payloads.
                fresh = (await db.execute(select(WhatsAppMessage).where(
                    WhatsAppMessage.id == message_uuid
                ).with_for_update())).scalar_one_or_none()
                if fresh is not None:
                    fresh.status = "failed"
                    fresh.error = type(exc).__name__[:120]
                    await db.commit()
                if isinstance(exc, WhatsAppProviderError) and not exc.retryable:
                    return "provider_rejected"
                # Provider exceptions may include raw response bodies. Never
                # propagate those into Celery failure logs or retry metadata.
                raise RuntimeError(f"WhatsApp send failed ({type(exc).__name__}).") from None

    try:
        return _run(go())
    except Exception as exc:
        logger.warning("whatsapp_notification_send_failed", message_id=message_id,
                       error_type=type(exc).__name__)
        if self.request.retries >= self.max_retries:
            raise
        safe_error = RuntimeError(f"WhatsApp notification dispatch error ({type(exc).__name__}).")
        raise self.retry(exc=safe_error, countdown=min(5 * (2 ** self.request.retries), 300)) from None


@celery_app.task(name="app.workers.tasks.dispatch_queued_whatsapp_notifications")
def dispatch_queued_whatsapp_notifications():
    """Recover outbox rows committed when the broker was temporarily unavailable."""
    async def go():
        from app.models.scheduling import WhatsAppMessage
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(WhatsAppMessage.id).where(
                WhatsAppMessage.status == "queued"
            ).order_by(WhatsAppMessage.created_at.asc()).limit(100))).scalars().all()
            for queued_id in rows:
                try:
                    dispatch_whatsapp_message.delay(str(queued_id))
                except Exception as exc:
                    logger.warning("whatsapp_notification_dispatch_deferred", message_id=str(queued_id),
                                   error_type=type(exc).__name__)
            return len(rows)
    return _run(go())


def _plivo_post_call_llm_mode() -> str:
    """Use the configured Groq analysis provider when the active stream uses it."""
    if settings.LLM_PROVIDER_MODE != "mock":
        return settings.LLM_PROVIDER_MODE
    adapter_path = settings.PLIVO_STREAM_LLM_ADAPTER.strip().lower()
    if (
        settings.PLIVO_STREAMING_ENABLED
        and settings.PLIVO_STREAM_LLM_MODE == "adapter"
        and settings.PLIVO_STREAM_USE_HOSTED_LLM
        and settings.GROQ_API_KEY.strip()
        and "groq" in adapter_path
    ):
        return "groq"
    return "mock"


def _call_job_claimable_filter(CallJob, now):
    """Pending jobs and expired pre-dial leases may be claimed by one worker."""
    lease_cutoff = now - timedelta(seconds=CALL_JOB_LOCK_LEASE_SECONDS)
    claimable = [
        (CallJob.status == "pending") & (CallJob.scheduled_at <= now),
        (CallJob.status == "locked") & (CallJob.updated_at <= lease_cutoff),
    ]
    from app.eligibility.engine import active_call_lock_testing_bypass_enabled

    if active_call_lock_testing_bypass_enabled():
        claimable.extend((
            (CallJob.status == "testing_pending") & (CallJob.scheduled_at <= now),
            (CallJob.status == "testing_locked") & (CallJob.updated_at <= lease_cutoff),
        ))
    return or_(*claimable)


async def _call_for_dial_job(db, job):
    from app.models.call import Call, CallEvent

    call_id = None
    if (job.reason or "").startswith("direct:"):
        try:
            call_id = uuid.UUID(job.reason.removeprefix("direct:"))
        except ValueError:
            return None
    else:
        event_result = await db.execute(select(CallEvent.call_id).where(
            CallEvent.tenant_id == job.tenant_id,
            CallEvent.event_type == "CALL_DIAL_REQUEST_STARTED",
            CallEvent.payload_json.contains(str(job.id)),
        ).order_by(CallEvent.created_at.desc()).limit(1))
        call_id = event_result.scalar_one_or_none()
    if call_id is None:
        return None
    result = await db.execute(select(Call).where(
        Call.id == call_id, Call.tenant_id == job.tenant_id,
    ).with_for_update())
    return result.scalar_one_or_none()


async def _release_dial_job_after_error(job_id: str, *, retryable: bool, error_type: str) -> bool:
    """Return true only if a repeat attempt is known to be safe before submit."""
    from app.models.scheduling import CallJob

    async with AsyncSessionLocal() as db:
        job = (await db.execute(
            select(CallJob).where(CallJob.id == uuid.UUID(job_id)).with_for_update()
        )).scalar_one_or_none()
        if job is None or job.status not in {"locked", "testing_locked"}:
            return False
        submitted = job.error == DIAL_REQUEST_STARTED
        if submitted:
            job.status = (
                "testing_dispatched" if job.status == "testing_locked" else "dispatched"
            )
            job.error = "Plivo submission began; awaiting provider status reconciliation. Automatic redial is disabled."
            call = await _call_for_dial_job(db, job)
            await db.commit()
            if call is not None:
                from app.services.call_service import reconcile_plivo_call_status
                await reconcile_plivo_call_status(db, call)
            logger.warning("dial_job_post_submission_preserved", job_id=job_id, call_found=call is not None)
            return False
        elif retryable:
            job.status = "testing_pending" if job.status == "testing_locked" else "pending"
            job.error = f"Worker attempt failed before provider submission ({error_type})."
        else:
            job.status = "failed"
            job.error = f"Worker retries exhausted before provider submission ({error_type})."
        await db.commit()
        return bool(not submitted and retryable)


async def _expire_direct_dial_reservation(db, job) -> None:
    """Fail an abandoned direct reservation; never redial an ambiguous request."""
    from app.models.call import Call
    from app.models.enums import CallStatus

    if job.error == DIAL_REQUEST_STARTED:
        job.status = "testing_dispatched" if job.status == "testing_locked" else "dispatched"
        job.error = "Plivo submission began; awaiting provider status reconciliation. Automatic redial is disabled."
        try:
            call_id = uuid.UUID((job.reason or "").removeprefix("direct:"))
        except ValueError:
            call_id = None
        if call_id is not None:
            call_result = await db.execute(select(Call).where(
                Call.id == call_id, Call.tenant_id == job.tenant_id,
            ).with_for_update())
            call = call_result.scalar_one_or_none()
            await db.commit()
            if call is not None:
                from app.services.call_service import reconcile_plivo_call_status
                await reconcile_plivo_call_status(db, call)
            return
    else:
        job.status = "failed"
        job.error = "Expired direct-dial reservation before provider submission."
        try:
            call_id = uuid.UUID((job.reason or "").removeprefix("direct:"))
        except ValueError:
            call_id = None
        if call_id is not None:
            call = (await db.execute(
                select(Call).where(Call.id == call_id, Call.tenant_id == job.tenant_id)
            )).scalar_one_or_none()
            if call is not None and call.status == CallStatus.QUEUED.value:
                call.status = CallStatus.FAILED.value
                call.end_reason = "Direct dial reservation expired before provider submission."
                call.ended_at = datetime.now(timezone.utc)
                from app.services.call_service import reconcile_terminal_call_state
                await reconcile_terminal_call_state(db, call)
    await db.commit()


def _run(coro):
    """Each task runs on a fresh event loop; dispose pooled asyncpg connections afterwards so the
    next task never reuses connections bound to a closed loop."""
    async def wrapper():
        from app.db.session import async_engine
        try:
            return await coro
        finally:
            await async_engine.dispose()
    return asyncio.run(wrapper())


@celery_app.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, retry_backoff_max=300, max_retries=5)
def process_crm_event(self, event_id: str):
    async def go():
        from app.models.crm import CRMConnection, CRMEvent
        from app.services import crm_service
        async with AsyncSessionLocal() as db:
            event = (await db.execute(select(CRMEvent).where(CRMEvent.id == uuid.UUID(event_id)))).scalar_one()
            conn = (await db.execute(select(CRMConnection).where(CRMConnection.id == event.crm_connection_id))).scalar_one()
            await crm_service.process_webhook_event(db, event, conn)
    _run(go())


@celery_app.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
def run_crm_sync(self, tenant_id: str, connection_id: str, job_type: str = "incremental"):
    logger.info("run_crm_sync_start", tenant_id=tenant_id, connection_id=connection_id, job_type=job_type)
    async def go():
        from app.models.crm import CRMConnection
        from app.services import crm_service
        async with AsyncSessionLocal() as db:
            conn = (await db.execute(select(CRMConnection).where(CRMConnection.id == uuid.UUID(connection_id),
                                                                 CRMConnection.tenant_id == uuid.UUID(tenant_id)))).scalar_one()
            # File uploads are represented by a pseudo-connection for CRM display
            # only; the imported rows are already persisted by lead_import_service.
            # They have no CRM provider to synchronize and must not enter retries.
            if conn.provider == "file_import":
                logger.info("run_crm_sync_skipped_local_import", tenant_id=tenant_id,
                            connection_id=connection_id, job_type=job_type)
                return
            job = await crm_service.run_sync_job(db, conn.tenant_id, conn, job_type)
            logger.info("run_crm_sync_complete", tenant_id=tenant_id, connection_id=connection_id, job_type=job_type,
                        new_leads=job.records_created)
    _run(go())


@celery_app.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=2)
def run_lead_import(self, job_id: str):
    """Runs the confirmed Excel/CSV import in the background - used for files with >200 rows."""
    async def go():
        from app.models.import_job import LeadImportJob
        from app.services.lead_import_service import run_import
        async with AsyncSessionLocal() as db:
            job = (await db.execute(select(LeadImportJob).where(LeadImportJob.id == uuid.UUID(job_id)))).scalar_one()
            await run_import(db, job)
    _run(go())


@celery_app.task
def reconcile_all_crms():
    """Polling/reconciliation fallback: catches anything webhooks missed."""
    async def go():
        from app.models.crm import CRMConnection
        from app.core.config import settings
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(CRMConnection).where(
                CRMConnection.status.in_(("connected", "synced"))
            ))).scalars().all()
            logger.info("reconcile_all_crms_start", count=len(rows), providers=[c.provider for c in rows])
            return [(str(c.tenant_id), str(c.id), c.provider) for c in rows]
    for tenant_id, connection_id, provider in _run(go()):
        logger.info("reconcile_enqueue", tenant_id=tenant_id, connection_id=connection_id, provider=provider)
        run_crm_sync.delay(tenant_id, connection_id, "reconciliation")


@celery_app.task
def dispatch_due_call_jobs():
    async def go():
        from app.models.scheduling import CallJob
        async with AsyncSessionLocal() as db:
            now = datetime.now(timezone.utc)
            rows = (await db.execute(select(CallJob.id).where(_call_job_claimable_filter(CallJob, now))
                                     .order_by(CallJob.priority, CallJob.scheduled_at, CallJob.id).limit(1))).scalars().all()
            return [str(j) for j in rows]
    for job_id in _run(go()):  # one queue head per tick; dispatch also enforces the global slot
        dial_call.delay(job_id)


@celery_app.task(bind=True, max_retries=3)
def dial_call(self, job_id: str):
    claim_error = None
    async def go():
        from app.models.lead import Lead, LeadCallState
        from app.models.scheduling import CallJob
        from app.models.tenant import Tenant, TenantBusinessRules
        from app.services.call_service import dispatch_call_job
        async with AsyncSessionLocal() as db:
            # claim the job atomically so two workers can't dial the same lead
            now = datetime.now(timezone.utc)
            job = (await db.execute(select(CallJob).where(
                CallJob.id == uuid.UUID(job_id), _call_job_claimable_filter(CallJob, now)
            ).with_for_update(skip_locked=True))).scalar_one_or_none()
            if job is None:
                return
            is_direct_reservation = (job.reason or "").startswith("direct:")
            if job.status == "locked" and is_direct_reservation:
                await _expire_direct_dial_reservation(db, job)
                logger.error("direct_dial_reservation_lease_expired", job_id=job_id)
                return
            if job.status in {"locked", "testing_locked"} and job.error == DIAL_REQUEST_STARTED:
                job.status = (
                    "testing_dispatched" if job.status == "testing_locked" else "dispatched"
                )
                job.error = "Plivo submission began; awaiting provider status reconciliation. Automatic redial is disabled."
                call = await _call_for_dial_job(db, job)
                await db.commit()
                if call is not None:
                    from app.services.call_service import reconcile_plivo_call_status
                    await reconcile_plivo_call_status(db, call)
                logger.warning("dial_call_lease_expired_after_provider_submission", job_id=job_id)
                return
            testing_worker_lease = job.status in {"testing_pending", "testing_locked"}
            job.status = "testing_locked" if testing_worker_lease else "locked"
            job.error = None
            await db.commit()
            lead = (await db.execute(select(Lead).where(Lead.id == job.lead_id))).scalar_one()
            tenant = (await db.execute(select(Tenant).where(Tenant.id == job.tenant_id))).scalar_one()
            rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == job.tenant_id))).scalar_one()
            state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
            # job itself is "locked" so exclude it from the active-job check by evaluating engine directly in dispatch
            await dispatch_call_job(db, job, tenant, rules, lead, state, settings_provider(), settings.BACKEND_URL)
    try:
        _run(go())
    except Exception as exc:
        retryable = self.request.retries < self.max_retries
        safe_to_retry = False
        try:
            safe_to_retry = _run(_release_dial_job_after_error(
                job_id,
                retryable=retryable,
                error_type=type(exc).__name__,
            ))
        except Exception as recovery_exc:
            logger.error(
                "dial_call_lease_recovery_failed",
                job_id=job_id,
                error_type=type(recovery_exc).__name__,
            )
        if retryable and safe_to_retry:
            logger.warning(
                "dial_call_retry_scheduled",
                job_id=job_id,
                retry_number=self.request.retries + 1,
                error_type=type(exc).__name__,
            )
            raise self.retry(
                exc=exc,
                countdown=min(5 * (2 ** self.request.retries), 300),
            )
        logger.error(
            "dial_call_retry_suppressed_or_exhausted",
            job_id=job_id,
            error_type=type(exc).__name__,
            safe_to_retry=safe_to_retry,
        )
        if retryable and not safe_to_retry:
            # A marker means the provider side effect may have happened. Ack
            # this task after preserving the reservation; a retry could dial twice.
            return
        raise


@celery_app.task
def reconcile_stale_plivo_calls():
    """Poll old Plivo calls and only close them on provider-confirmed terminal status."""
    async def go():
        from app.models.call import Call
        from app.models.enums import CallStatus
        from app.services.call_service import reconcile_plivo_call_status

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=CALL_JOB_LOCK_LEASE_SECONDS)
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Call).where(
                Call.telephony_provider == "plivo",
                Call.status.in_((
                    CallStatus.QUEUED.value, CallStatus.DIALING.value,
                    CallStatus.RINGING.value, CallStatus.IN_PROGRESS.value,
                )),
                Call.updated_at <= cutoff,
            ).order_by(Call.updated_at.asc()).limit(100))
            calls = list(result.scalars().all())
            outcomes = []
            for call in calls:
                outcomes.append(await reconcile_plivo_call_status(db, call))
            logger.info("stale_plivo_call_reconciliation_completed", calls_checked=len(calls))
            return outcomes
    return _run(go())


@celery_app.task(bind=True, max_retries=5)
def process_plivo_post_call_pipeline(self, call_id: str):
    """Run analysis after the Plivo stream has persisted its captured text frames."""
    async def go():
        from app.models.call import Call, CallAnalysis, CallEvent
        from app.models.enums import CallStatus
        from app.services.call_service import execute_post_call_pipeline

        async with AsyncSessionLocal() as db:
            call = (await db.execute(
                select(Call).where(Call.id == uuid.UUID(call_id), Call.telephony_provider == "plivo")
            )).scalar_one_or_none()
            if call is None or call.status != CallStatus.COMPLETED.value:
                return "call_not_completed"
            analysis = (await db.execute(
                select(CallAnalysis).where(CallAnalysis.call_id == call.id)
            )).scalar_one_or_none()
            if analysis is not None:
                from app.services.whatsapp_notification_service import (
                    enqueue_whatsapp_notification, should_notify_interested_outcome,
                )
                if should_notify_interested_outcome(analysis):
                    queued = await enqueue_whatsapp_notification(
                        db, tenant_id=call.tenant_id, lead_id=call.lead_id,
                        call_id=call.id, event_type="interested",
                    )
                    logger.info("whatsapp_post_call_notification_evaluated", call_id=call_id,
                                queued=bool(queued.get("queued")), reason=queued.get("reason"),
                                existing_analysis=True)
                    from app.services.sales_email_notification_service import enqueue_interested
                    try:
                        email_result = await enqueue_interested(
                            db, tenant_id=call.tenant_id, lead_id=call.lead_id, call_id=call.id
                        )
                        logger.info("sales_email_interested_evaluated", call_id=call_id,
                                    queued=bool(email_result.get("queued")), reason=email_result.get("reason"))
                    except Exception as email_exc:
                        await db.rollback()
                        logger.warning("sales_email_interested_enqueue_failed", call_id=call_id,
                                       error_type=type(email_exc).__name__)
                return "already_processed"
            event = (await db.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call.id,
                    CallEvent.event_type == "PLIVO_STREAM_TRANSCRIPT",
                ).order_by(CallEvent.created_at.desc()).limit(1)
            )).scalars().first()
            if event is None:
                logger.info("plivo_post_call_skipped_transcript_missing", call_id=call_id)
                return "transcript_unavailable"
            import json
            try:
                segments = json.loads(event.payload_json or "[]")
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("Stored Plivo transcript event is invalid.") from exc
            if not isinstance(segments, list) or not segments:
                logger.info("plivo_post_call_skipped_transcript_empty", call_id=call_id)
                return "transcript_unavailable"
            segments = [
                item for item in segments
                if isinstance(item, dict)
                and item.get("speaker") in ("ai", "customer")
                and isinstance(item.get("text"), str)
                and item["text"].strip()
            ]
            if not segments:
                logger.info("plivo_post_call_skipped_transcript_unusable", call_id=call_id)
                return "transcript_unavailable"
            full_text = "\n".join(item["text"] for item in segments)
            from app.core.config import settings
            llm_mode = _plivo_post_call_llm_mode()
            if settings.LLM_PROVIDER_MODE == "mock" and llm_mode == "groq":
                # The live Plivo pipeline can deliberately use Groq while the
                # legacy/general LLM provider remains mock. Reuse that same
                # configured provider for post-call structured analysis.
                llm_mode = "groq"
                logger.info("plivo_post_call_using_active_stream_llm", call_id=call_id, provider="groq")
            if llm_mode == "mock":
                from app.models.call import Transcript
                from app.services.call_service import save_transcript

                existing_transcript = (await db.execute(
                    select(Transcript).where(Transcript.call_id == call.id)
                )).scalar_one_or_none()
                if existing_transcript is None:
                    await save_transcript(db, call, segments)
                logger.warning(
                    "plivo_post_call_analysis_skipped_mock_llm",
                    call_id=call_id,
                    transcript_persisted=True,
                )
                return "transcript_persisted_analysis_unconfigured"
            _, completed_analysis = await execute_post_call_pipeline(
                db, call, segments, full_text=full_text, llm_mode=llm_mode
            )
            from app.services.whatsapp_notification_service import (
                enqueue_whatsapp_notification, should_notify_interested_outcome,
            )
            if should_notify_interested_outcome(completed_analysis):
                result = await enqueue_whatsapp_notification(
                    db,
                    tenant_id=call.tenant_id,
                    lead_id=call.lead_id,
                    call_id=call.id,
                    event_type="interested",
                )
                logger.info("whatsapp_post_call_notification_evaluated", call_id=call_id,
                            queued=bool(result.get("queued")), reason=result.get("reason"))
                try:
                    from app.services.sales_email_notification_service import enqueue_interested
                    email_result = await enqueue_interested(
                        db, tenant_id=call.tenant_id, lead_id=call.lead_id, call_id=call.id
                    )
                    logger.info("sales_email_interested_evaluated", call_id=call_id,
                                queued=bool(email_result.get("queued")), reason=email_result.get("reason"))
                except Exception as email_exc:
                    await db.rollback()
                    logger.warning("sales_email_interested_enqueue_failed", call_id=call_id,
                                   error_type=type(email_exc).__name__)
            return "processed"

    try:
        return _run(go())
    except Exception as exc:
        logger.error("plivo_post_call_pipeline_failed", call_id=call_id, error_type=type(exc).__name__)
        if self.request.retries >= self.max_retries:
            raise
        raise self.retry(exc=exc, countdown=min(5 * (2 ** self.request.retries), 300))


def settings_provider() -> str:
    from app.core.vobiz_config import active_telephony_provider
    return active_telephony_provider(settings.TELEPHONY_PROVIDER_MODE)


@celery_app.task
def enqueue_due_callbacks():
    async def go():
        from app.models.lead import Lead, LeadCallState
        from app.models.scheduling import Callback
        from app.models.tenant import Tenant, TenantBusinessRules
        from app.services.eligibility_service import enqueue_call_if_eligible
        async with AsyncSessionLocal() as db:
            due = (await db.execute(select(Callback).where(Callback.status == "scheduled",
                                                           Callback.callback_at <= datetime.now(timezone.utc)))).scalars().all()
            for cb in due:
                lead = (await db.execute(select(Lead).where(Lead.id == cb.lead_id))).scalar_one()
                state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
                tenant = (await db.execute(select(Tenant).where(Tenant.id == cb.tenant_id))).scalar_one()
                rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == cb.tenant_id))).scalar_one()
                state.callback_at = None  # callback is now due; eligibility re-checks hours/DNC/etc.
                queued, _ = await enqueue_call_if_eligible(db, tenant, rules, lead, state, reason_hint=f"callback:{cb.id}")
                if queued:
                    cb.status = "completed"
                    await db.commit()
    _run(go())
