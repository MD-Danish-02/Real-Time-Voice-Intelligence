from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_async_db
from app.models.tenant import TenantBusinessRules
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.models.crm import CRMConnection
from app.models.lead import Lead
from app.schemas.tenant import BusinessRulesOut, BusinessRulesUpdate
from app.security.rbac import require_admin, require_any_role
from app.security.tenant import RequestContext, get_current_tenant
from app.services import audit_service

router = APIRouter(prefix="/tenants", tags=["tenants"])


@router.get("/me")
async def my_tenant(tenant=Depends(get_current_tenant)):
    return {"id": str(tenant.id), "name": tenant.name, "plan": tenant.plan}


@router.get("/business-rules", response_model=BusinessRulesOut)
async def get_rules(ctx: RequestContext = Depends(require_any_role), db: AsyncSession = Depends(get_async_db)):
    return (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == ctx.tenant_id))).scalar_one()


@router.put("/business-rules", response_model=BusinessRulesOut)
async def update_rules(payload: BusinessRulesUpdate, ctx: RequestContext = Depends(require_admin),
                       db: AsyncSession = Depends(get_async_db)):
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == ctx.tenant_id))).scalar_one()
    changed = payload.model_dump(exclude_unset=True)
    for k, v in changed.items():
        setattr(rules, k, v)
    await db.commit()
    await db.refresh(rules)
    await audit_service.record(db, tenant_id=ctx.tenant_id, actor_user_id=ctx.user_id, action="integration.changed",
                               resource_type="business_rules", metadata=changed)
    return rules


@router.get("/ai-status", summary="Real setup/AI readiness derived from the database")
async def ai_status(
    request: Request,
    ctx: RequestContext = Depends(require_any_role),
    db: AsyncSession = Depends(get_async_db),
):
    healthy_crm_statuses = ("connected", "synced")
    crm_count = (await db.execute(select(func.count()).select_from(CRMConnection).where(
        CRMConnection.tenant_id == ctx.tenant_id, CRMConnection.status.in_(healthy_crm_statuses)
    ))).scalar_one()
    lead_count = (await db.execute(select(func.count()).select_from(Lead).where(
        Lead.tenant_id == ctx.tenant_id
    ))).scalar_one()
    knowledge_count = (await db.execute(select(func.count()).select_from(KnowledgeDocument).where(
        KnowledgeDocument.tenant_id == ctx.tenant_id, KnowledgeDocument.status == "processed"
    ))).scalar_one()
    knowledge_chunks = (await db.execute(
        select(func.count()).select_from(KnowledgeChunk).join(
            KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id
        ).where(
            KnowledgeChunk.tenant_id == ctx.tenant_id,
            KnowledgeDocument.tenant_id == ctx.tenant_id,
            KnowledgeDocument.status == "processed",
        )
    )).scalar_one()
    rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == ctx.tenant_id))).scalar_one()
    from app.core.config import settings

    voices = getattr(request.app.state, "piper_voices", {})
    tts_ready = (
        settings.PLIVO_STREAMING_ENABLED
        and settings.TTS_PROVIDER_NAME == "piper"
        and bool(getattr(request.app.state, "piper_ready", False))
        and isinstance(voices, dict)
        and bool(voices.get("hi"))
        and bool(voices.get("en"))
    )
    telephony_ready = settings.TELEPHONY_PROVIDER_MODE.strip().lower() == "plivo"
    llm_ready = False
    if settings.PLIVO_STREAMING_ENABLED:
        try:
            from app.voice_pipeline.plivo_stream import validate_stream_adapter_configuration

            validate_stream_adapter_configuration()
            llm_ready = (
                bool(settings.GROQ_API_KEY.strip())
                if "groq" in settings.PLIVO_STREAM_LLM_ADAPTER.strip().lower()
                else True
            )
        except Exception:
            llm_ready = False
    crm_ready = bool(crm_count)
    knowledge_ready = bool(knowledge_count and knowledge_chunks)
    voice_pipeline_ready = bool(telephony_ready and tts_ready and llm_ready)
    ai_ready = bool(crm_ready and knowledge_ready and voice_pipeline_ready)
    return {
        "crm_connected": crm_count,
        "lead_count": lead_count,
        "knowledge_count": knowledge_count,
        "knowledge_chunk_count": knowledge_chunks,
        "knowledge_ready": knowledge_ready,
        "voice_pipeline_ready": voice_pipeline_ready,
        "tts_ready": tts_ready,
        "llm_ready": llm_ready,
        "ai_ready": ai_ready,
        "agent_active": bool(ai_ready and rules.auto_call_enabled),
        "auto_call_enabled": rules.auto_call_enabled,
    }
