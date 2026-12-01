"""Tenant-scoped callback visibility and schedule maintenance endpoints."""
from datetime import datetime, timezone
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.session import get_async_db
from app.models.enums import CallbackStatus
from app.models.lead import Lead, LeadCallState
from app.models.scheduling import Callback
from app.security.rbac import require_admin, require_any_role
from app.security.tenant import RequestContext

router = APIRouter(prefix="/callbacks", tags=["callbacks"])

_EDITABLE_STATUSES = {
    CallbackStatus.SCHEDULED.value,
    CallbackStatus.DUE.value,
    CallbackStatus.COMPLETED.value,
    CallbackStatus.CANCELED.value,
}


class CallbackUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callback_at: Optional[datetime] = None
    reason: Optional[str] = Field(default=None, max_length=255)
    status: Optional[str] = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in _EDITABLE_STATUSES:
            raise ValueError("Callback status must be scheduled, completed, or canceled.")
        return value


def _callback_payload(callback: Callback, lead: Lead) -> dict:
    return {
        "id": str(callback.id),
        "tenant_id": str(callback.tenant_id),
        "lead_id": str(callback.lead_id),
        "lead_name": lead.name,
        "lead_phone": lead.phone,
        "call_id": str(callback.call_id) if callback.call_id else None,
        "callback_at": callback.callback_at.isoformat(),
        "timezone": callback.timezone,
        "reason": callback.reason,
        "status": callback.status,
        "created_at": callback.created_at.isoformat(),
        "updated_at": callback.updated_at.isoformat(),
    }


@router.get("")
async def list_callbacks(
    status: Optional[str] = Query(default=None, max_length=24),
    limit: int = Query(default=100, ge=1, le=250),
    offset: int = Query(default=0, ge=0),
    ctx: RequestContext = Depends(require_any_role),
    db: AsyncSession = Depends(get_async_db),
):
    query = select(Callback, Lead).join(
        Lead,
        (Lead.id == Callback.lead_id) & (Lead.tenant_id == Callback.tenant_id),
    ).where(Callback.tenant_id == ctx.tenant_id)
    if status:
        query = query.where(Callback.status == status)
    rows = await db.execute(
        query.order_by(Callback.callback_at.asc(), Callback.created_at.desc()).offset(offset).limit(limit)
    )
    return [_callback_payload(callback, lead) for callback, lead in rows.all()]


@router.patch("/{callback_id}")
async def update_callback(
    callback_id: uuid.UUID,
    payload: CallbackUpdate,
    ctx: RequestContext = Depends(require_admin),
    db: AsyncSession = Depends(get_async_db),
):
    callback = (await db.execute(
        select(Callback).where(
            Callback.id == callback_id,
            Callback.tenant_id == ctx.tenant_id,
        ).with_for_update()
    )).scalar_one_or_none()
    if callback is None:
        raise AppError("CALLBACK_NOT_FOUND", "Callback was not found.", status_code=404)

    previous_callback_at = callback.callback_at
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise AppError("EMPTY_CALLBACK_UPDATE", "Provide at least one callback field to update.", status_code=422)
    if "callback_at" in changes and changes["callback_at"] is not None:
        callback_at = changes["callback_at"]
        if callback_at.tzinfo is None or callback_at.utcoffset() is None:
            raise AppError("INVALID_CALLBACK_TIME", "callback_at must include a timezone.", status_code=422)
        if changes.get("status", callback.status) == CallbackStatus.SCHEDULED.value:
            if callback_at.astimezone(timezone.utc) <= datetime.now(timezone.utc):
                raise AppError("INVALID_CALLBACK_TIME", "A scheduled callback must be in the future.", status_code=422)
        callback.callback_at = callback_at.astimezone(timezone.utc)
    elif "callback_at" in changes:
        raise AppError("INVALID_CALLBACK_TIME", "callback_at cannot be null.", status_code=422)
    if "reason" in changes:
        callback.reason = changes["reason"]
    if "status" in changes and changes["status"] is not None:
        callback.status = changes["status"]

    call_state = (await db.execute(
        select(LeadCallState).where(
            LeadCallState.lead_id == callback.lead_id,
            LeadCallState.tenant_id == ctx.tenant_id,
        ).with_for_update()
    )).scalar_one_or_none()
    if call_state is not None:
        if callback.status in {CallbackStatus.SCHEDULED.value, CallbackStatus.DUE.value}:
            call_state.callback_at = callback.callback_at
        elif call_state.callback_at in {previous_callback_at, callback.callback_at}:
            next_callback = (await db.execute(
                select(Callback.callback_at).where(
                    Callback.lead_id == callback.lead_id,
                    Callback.tenant_id == ctx.tenant_id,
                    Callback.id != callback.id,
                    Callback.status.in_([CallbackStatus.SCHEDULED.value, CallbackStatus.DUE.value]),
                ).order_by(Callback.callback_at.asc()).limit(1)
            )).scalar_one_or_none()
            call_state.callback_at = next_callback

    await db.commit()
    await db.refresh(callback)
    lead = (await db.execute(
        select(Lead).where(Lead.id == callback.lead_id, Lead.tenant_id == ctx.tenant_id)
    )).scalar_one_or_none()
    if lead is None:
        raise AppError("CALLBACK_LEAD_NOT_FOUND", "The callback lead no longer exists.", status_code=404)
    return _callback_payload(callback, lead)
