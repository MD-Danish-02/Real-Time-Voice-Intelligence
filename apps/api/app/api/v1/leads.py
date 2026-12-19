import uuid
import json
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.session import get_async_db
from app.models.call import Call
from app.models.enums import CallJobStatus, CallStatus, CallingStatus
from app.models.lead import Lead, LeadCallState
from app.models.scheduling import CallJob, Callback, Meeting
from app.models.tenant import Tenant, TenantBusinessRules
from app.schemas.common import Page
from app.schemas.lead import LeadCallStateOut, LeadDetailOut, LeadOut
from app.security.rbac import require_manager, require_any_role
from app.security.tenant import RequestContext
from app.services.eligibility_service import check_eligibility, enqueue_call_if_eligible
from app.services.crm_service import display_lead_phone, normalize_phone

router = APIRouter(prefix="/leads", tags=["leads"])

SORTABLE = {"created_at": Lead.created_at, "name": Lead.name, "crm_status": Lead.crm_status}


def _visible_calling_status(state: Optional[LeadCallState]) -> str:
    if state is None:
        return CallingStatus.NOT_CALLED.value
    status = state.calling_status or CallingStatus.NOT_CALLED.value
    if status == CallingStatus.NOT_CALLED.value and getattr(state, "last_call_result", None) == "failed":
        # No provider-accepted attempt is not the same as no activity. Preserve
        # counters/retry eligibility while exposing the recorded dial failure.
        return "failed"
    if status == CallingStatus.CALLED.value and state.attempt_count < 1:
        return CallingStatus.NOT_CALLED.value
    return status


@router.get("", response_model=Page[LeadOut])
async def list_leads(q: Optional[str] = None, crm_status: Optional[str] = None, page: int = Query(1, ge=1),
                     page_size: int = Query(25, ge=1, le=100), sort: str = "created_at", desc: bool = True,
                     ctx: RequestContext = Depends(require_any_role), db: AsyncSession = Depends(get_async_db)):
    stmt = select(Lead).where(Lead.tenant_id == ctx.tenant_id)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Lead.name.ilike(like), Lead.email.ilike(like), Lead.phone.ilike(like),
                              Lead.company.ilike(like)))
    if crm_status:
        stmt = stmt.where(Lead.crm_status == crm_status)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    col = SORTABLE.get(sort, Lead.created_at)
    stmt = stmt.order_by(col.desc() if desc else col.asc()).offset((page - 1) * page_size).limit(page_size)
    items = (await db.execute(stmt)).scalars().all()
    state_rows = await db.execute(select(LeadCallState).where(
        LeadCallState.tenant_id == ctx.tenant_id, LeadCallState.lead_id.in_([lead.id for lead in items])
    )) if items else None
    states = {state.lead_id: state for state in state_rows.scalars().all()} if state_rows else {}
    output = []
    for lead in items:
        state = states.get(lead.id)
        row = LeadOut.model_validate(lead).model_dump()
        phone = display_lead_phone(lead.phone, lead.normalized_phone, lead.source_metadata_json)
        row.update({
            "phone": phone,
            "phone_valid": normalize_phone(lead.phone or lead.normalized_phone) is not None,
            "source_type": lead.crm_provider,
            "custom_fields": json.loads(lead.custom_fields_json or "{}"),
            "calling_status": _visible_calling_status(state),
            "attempt_count": state.attempt_count if state else 0,
            "do_not_call": state.do_not_call if state else False,
            "eligible": state.eligible if state else False,
        })
        output.append(row)
    return Page[LeadOut](items=output, total=total, page=page, page_size=page_size)


async def _load(db, ctx, lead_id):
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id, Lead.tenant_id == ctx.tenant_id))).scalar_one_or_none()
    if lead is None:
        raise AppError("LEAD_NOT_FOUND", "Lead not found.", status_code=404)
    return lead


@router.get("/{lead_id}", response_model=LeadDetailOut)
async def get_lead(lead_id: uuid.UUID, ctx: RequestContext = Depends(require_any_role),
                   db: AsyncSession = Depends(get_async_db)):
    lead = await _load(db, ctx, lead_id)
    state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id,
                                                          LeadCallState.tenant_id == ctx.tenant_id))).scalar_one_or_none()
    out = LeadDetailOut.model_validate(lead)
    out.phone = display_lead_phone(lead.phone, lead.normalized_phone, lead.source_metadata_json)
    out.phone_valid = normalize_phone(lead.phone or lead.normalized_phone) is not None
    out.custom_fields = json.loads(lead.custom_fields_json or "{}")
    out.call_state = LeadCallStateOut.model_validate(state) if state else None
    if out.call_state:
        out.call_state.calling_status = _visible_calling_status(state)
    out.calling_status = _visible_calling_status(state)
    return out


@router.delete("/{lead_id}", summary="Delete a lead and safely detach call history")
async def delete_lead(lead_id: uuid.UUID, ctx: RequestContext = Depends(require_manager),
                      db: AsyncSession = Depends(get_async_db)):
    lead = await _load(db, ctx, lead_id)
    active_calls = await db.execute(
        select(Call.id).where(
            Call.tenant_id == ctx.tenant_id,
            Call.lead_id == lead.id,
            Call.status.in_((CallStatus.QUEUED.value, CallStatus.DIALING.value,
                             CallStatus.RINGING.value, CallStatus.IN_PROGRESS.value)),
        ).limit(1)
    )
    if active_calls.scalar_one_or_none() is not None:
        raise AppError("LEAD_CALL_ACTIVE", "This lead cannot be deleted while a call is active.", status_code=409)

    active_jobs = await db.execute(
        select(CallJob.id).where(
            CallJob.tenant_id == ctx.tenant_id,
            CallJob.lead_id == lead.id,
            CallJob.status.in_((
                CallJobStatus.PENDING.value, CallJobStatus.LOCKED.value, CallJobStatus.DISPATCHED.value,
                CallJobStatus.TESTING_PENDING.value,
                CallJobStatus.TESTING_RESERVED.value, CallJobStatus.TESTING_LOCKED.value,
                CallJobStatus.TESTING_DISPATCHED.value,
            )),
        ).limit(1)
    )
    if active_jobs.scalar_one_or_none() is not None:
        raise AppError("LEAD_CALL_JOB_ACTIVE", "This lead cannot be deleted while a call job is active.", status_code=409)

    # Preserve call/transcript/audit history while removing lead-owned work.
    await db.execute(update(Call).where(
        Call.tenant_id == ctx.tenant_id, Call.lead_id == lead.id,
    ).values(lead_id=None))
    await db.execute(delete(CallJob).where(CallJob.tenant_id == ctx.tenant_id, CallJob.lead_id == lead.id))
    await db.execute(delete(LeadCallState).where(
        LeadCallState.tenant_id == ctx.tenant_id, LeadCallState.lead_id == lead.id,
    ))
    await db.execute(delete(Callback).where(Callback.tenant_id == ctx.tenant_id, Callback.lead_id == lead.id))
    await db.execute(delete(Meeting).where(Meeting.tenant_id == ctx.tenant_id, Meeting.lead_id == lead.id))
    await db.delete(lead)
    await db.commit()
    return {"deleted": True, "lead_id": str(lead_id)}


@router.get("/{lead_id}/eligibility")
async def lead_eligibility(lead_id: uuid.UUID, ctx: RequestContext = Depends(require_any_role),
                           db: AsyncSession = Depends(get_async_db)):
    lead = await _load(db, ctx, lead_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == ctx.tenant_id))).scalar_one()
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == ctx.tenant_id))).scalar_one()
    state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
    r = await check_eligibility(db, tenant, rules, lead, state)
    return {"eligible": r.eligible, "reason": r.reason, "next_action": r.next_action}


@router.post("/{lead_id}/call", summary="Queue an AI call (still subject to eligibility)")
async def call_lead(lead_id: uuid.UUID, ctx: RequestContext = Depends(require_manager),
                    db: AsyncSession = Depends(get_async_db)):
    lead = await _load(db, ctx, lead_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == ctx.tenant_id))).scalar_one()
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == ctx.tenant_id))).scalar_one()
    state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
    queued, reason = await enqueue_call_if_eligible(db, tenant, rules, lead, state, reason_hint="manual")
    return {"queued": queued, "reason": reason}


@router.post("/{lead_id}/do-not-call")
async def set_dnc(lead_id: uuid.UUID, value: bool = True, ctx: RequestContext = Depends(require_manager),
                  db: AsyncSession = Depends(get_async_db)):
    lead = await _load(db, ctx, lead_id)
    state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == lead.id))).scalar_one()
    state.manual_do_not_call = value
    from app.services.dnc_service import apply_dnc_state
    await apply_dnc_state(db, ctx.tenant_id, lead, state)
    await db.commit()
    return {"do_not_call": state.do_not_call, "manual_do_not_call": state.manual_do_not_call}
