import uuid
from datetime import datetime, timezone

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import get_redis
from app.core.logging import get_logger
from app.eligibility.engine import (
    EligibilityResult,
    active_call_lock_testing_bypass_enabled,
    evaluate_eligibility,
)
from app.models.call import Call
from app.models.enums import CallJobStatus, CallStatus
from app.models.lead import Lead, LeadCallState
from app.models.scheduling import CallJob
from app.models.tenant import Tenant, TenantBusinessRules

logger = get_logger("services.eligibility")

_LOCK_TTL_SECONDS = 120
_RELEASE_IF_OWNER_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _integrity_constraint_name(exc: IntegrityError) -> str | None:
    """Find the PostgreSQL constraint name through SQLAlchemy/driver wrappers."""
    pending = [exc, getattr(exc, "orig", None)]
    seen = set()
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        diagnostic = getattr(error, "diag", None)
        name = getattr(diagnostic, "constraint_name", None) or getattr(error, "constraint_name", None)
        if name:
            return str(name)
        pending.extend((getattr(error, "__cause__", None), getattr(error, "__context__", None)))
    return None


def _get_redis() -> Redis:
    return get_redis()


async def _release_owned_lock(redis_client, lock_key: str, lock_token: str) -> int:
    """Delete an enqueue lock only if its random owner token still matches."""
    return await redis_client.eval(_RELEASE_IF_OWNER_SCRIPT, 1, lock_key, lock_token)


async def _has_active_call_job(db: AsyncSession, lead_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(CallJob).where(
            CallJob.lead_id == lead_id,
            CallJob.status.in_([CallJobStatus.PENDING.value, CallJobStatus.LOCKED.value,
                                 CallJobStatus.DISPATCHED.value, CallJobStatus.TESTING_RESERVED.value,
                                 CallJobStatus.TESTING_PENDING.value, CallJobStatus.TESTING_LOCKED.value,
                                 CallJobStatus.TESTING_DISPATCHED.value]),
        )
    )
    return result.scalar_one_or_none() is not None


async def _has_active_call(db: AsyncSession, lead_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(Call.id).where(
            Call.lead_id == lead_id,
            Call.status.in_((
                CallStatus.QUEUED.value, CallStatus.DIALING.value,
                CallStatus.RINGING.value, CallStatus.IN_PROGRESS.value,
            )),
        ).limit(1)
    )
    return result.scalar_one_or_none() is not None


async def check_eligibility(
    db: AsyncSession, tenant: Tenant, rules: TenantBusinessRules, lead: Lead, call_state: LeadCallState,
) -> EligibilityResult:
    active_job = await _has_active_call_job(db, lead.id)
    active_call = await _has_active_call(db, lead.id)
    return evaluate_eligibility(
        tenant=tenant, rules=rules, lead=lead, call_state=call_state,
        already_has_active_call_job=active_job,
        active_call_exists=active_call,
    )


async def enqueue_call_if_eligible(
    db: AsyncSession, tenant: Tenant, rules: TenantBusinessRules, lead: Lead, call_state: LeadCallState,
    *, reason_hint: str = "auto",
) -> tuple[bool, str]:
    """
    Acquires a short-lived Redis lock keyed on the lead before doing the
    eligibility check + insert, so two concurrent triggers (webhook +
    polling reconciliation, for instance) can never both queue the same
    lead. The DB unique constraint on (tenant_id, idempotency_key) is the
    second, durable layer of the same protection.
    """
    lock_key = f"lead-call-lock:{lead.tenant_id}:{lead.id}"
    bypass_active_lock = active_call_lock_testing_bypass_enabled()
    r = None
    got_lock = False
    lock_token = None
    if not bypass_active_lock:
        import secrets

        r = _get_redis()
        lock_token = secrets.token_urlsafe(32)
        got_lock = await r.set(lock_key, lock_token, nx=True, ex=_LOCK_TTL_SECONDS)
        if not got_lock:
            return False, "ALREADY_LOCKED"

    try:
        result = await check_eligibility(db, tenant, rules, lead, call_state)
        if not result.eligible:
            return False, result.reason

        # Replaying the durable lead.created outbox must never create another
        # call even if its first job has already completed and attempt_count
        # has advanced. Other retry/callback paths remain attempt-scoped.
        idempotency_key = (
            f"{lead.id}:new_lead" if reason_hint == "new_lead"
            else f"{lead.id}:{call_state.attempt_count + 1}:{reason_hint}"
        )
        job = CallJob(
            tenant_id=lead.tenant_id, lead_id=lead.id, scheduled_at=datetime.now(timezone.utc),
            attempt_number=call_state.attempt_count + 1, idempotency_key=idempotency_key, reason=result.reason,
            status=(
                CallJobStatus.TESTING_PENDING.value
                if bypass_active_lock
                else CallJobStatus.PENDING.value
            ),
        )
        db.add(job)
        call_state.calling_status = "queued"
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            constraint_name = _integrity_constraint_name(exc)
            if constraint_name == "uq_call_jobs_one_active_per_lead":
                logger.info(
                    "call_job_active_lead_conflict",
                    lead_id=str(lead.id),
                    constraint_name=constraint_name,
                )
                return False, "ALREADY_QUEUED_OR_CALLING"
            if constraint_name and constraint_name != "uq_call_job_tenant_idempotency":
                logger.error(
                    "call_job_reservation_integrity_error",
                    lead_id=str(lead.id),
                    constraint_name=constraint_name,
                )
            return False, "DUPLICATE_IDEMPOTENCY_KEY"
        return True, result.reason
    finally:
        if got_lock and r is not None and lock_token is not None:
            try:
                await _release_owned_lock(r, lock_key, lock_token)
            except Exception:
                # The lease expires automatically. Never fall back to DEL:
                # the key may already belong to a newer enqueue attempt.
                logger.warning("eligibility_lock_release_failed", lead_id=str(lead.id))


async def final_pre_dial_check(
    db: AsyncSession, tenant: Tenant, rules: TenantBusinessRules, lead: Lead, call_state: LeadCallState,
) -> EligibilityResult:
    """
    Re-evaluates eligibility immediately before dialing, using fresh state
    loaded right before this call. If the CRM status flipped to a
    disallowed value (e.g. DO_NOT_CALL) between queueing and dispatch,
    this catches it and the dial is aborted.
    """
    active_job = await _has_active_call_job(db, lead.id)
    active_call = await _has_active_call(db, lead.id)
    return evaluate_eligibility(
        tenant=tenant, rules=rules, lead=lead, call_state=call_state,
        already_has_active_call_job=active_job, active_call_exists=active_call,
    )
