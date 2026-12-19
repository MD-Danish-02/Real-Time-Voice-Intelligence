"""Independent Vobiz callbacks and bidirectional media endpoint."""
import asyncio
import contextlib
import uuid
from types import SimpleNamespace
from xml.etree.ElementTree import Element, SubElement, tostring
from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import Response
from sqlalchemy import select
from app.core.config import settings, voice_profile_for_tenant
from app.core.redis import get_redis
from app.core.vobiz_config import vobiz_settings
from app.core.vobiz_security import callback_token, verify_token, verify_vobiz_callback
from app.db.session import AsyncSessionLocal
from app.models.lead import Lead, LeadCallState
from app.models.tenant import Tenant, TenantBusinessRules
from app.services.vobiz_call_service import ACTIVE, TERMINAL, load_call, apply_status, persist_turns
import structlog
from app.core.vobiz_logging import install_vobiz_url_filter

install_vobiz_url_filter()
logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/vobiz", tags=["vobiz"])


@router.get("/readiness")
async def readiness(request: Request):
    from app.core.vobiz_config import active_telephony_provider, vobiz_readiness
    error = vobiz_readiness(settings.BACKEND_URL)
    piper_ready = bool(getattr(request.app.state, "piper_ready", False))
    return {"provider":"vobiz", "active":active_telephony_provider(settings.TELEPHONY_PROVIDER_MODE) == "vobiz",
            "configured":error is None, "piper_ready":piper_ready,
            "ready":error is None and piper_ready, "reason":error}


def callback_status(form):
    event = str(form.get("Event", "")).lower()
    state = str(form.get("CallStatus") or form.get("Status") or "").lower()
    if event == "hangup":
        return {"busy":"busy", "no-answer":"no_answer", "failed":"failed", "canceled":"canceled"}.get(state, "completed")
    if event == "startapp":
        return "in_progress"
    return {"ring":"ringing", "ringing":"ringing", "in-progress":"in_progress"}.get(state or event, "unknown")


async def verified_form(request, call_id):
    if not verify_token(request.query_params.get("token"), call_id):
        raise HTTPException(403, "Invalid callback authorization")
    form = dict(await request.form())
    origin = (vobiz_settings.VOBIZ_PUBLIC_URL or settings.BACKEND_URL).rstrip("/")
    if not verify_vobiz_callback(origin + request.url.path, dict(request.headers), form):
        raise HTTPException(403, "Invalid Vobiz signature")
    if not isinstance(form.get("CallUUID"), str) or not form["CallUUID"]:
        raise HTTPException(400, "Missing provider call identifier")
    return form


async def bound_call(db, call_id, form):
    call = await load_call(db, call_id, lock=True)
    if call is None:
        raise HTTPException(404, "Call unavailable")
    # Callbacks may beat the REST dial response. Signed, call-token-bound callbacks
    # can establish the provider ID once; subsequent callbacks must match it.
    if call.provider_call_id not in (None, form["CallUUID"]):
        raise HTTPException(409, "Provider call mismatch")
    call.provider_call_id = form["CallUUID"]
    return call


@router.post("/answer/{call_id}")
async def answer(call_id: uuid.UUID, request: Request):
    form = await verified_form(request, str(call_id))
    async with AsyncSessionLocal() as db:
        call = await bound_call(db, call_id, form)
        if call.status in TERMINAL:
            return Response("<Response><Hangup /></Response>", media_type="application/xml")
        await apply_status(db, call, "in_progress")
    origin = (vobiz_settings.VOBIZ_PUBLIC_URL or settings.BACKEND_URL).rstrip("/")
    root = Element("Response")
    stream = SubElement(root, "Stream", bidirectional="true", keepCallAlive="true",
                        audioTrack="inbound", contentType="audio/x-mulaw;rate=8000", maxRetries="0")
    stream.text = origin.replace("https://", "wss://", 1) + f"/api/v1/vobiz/stream/{call_id}?token={callback_token(call_id, 'stream')}"
    return Response(tostring(root, encoding="unicode"), media_type="application/xml")


@router.post("/status/{call_id}")
async def status(call_id: uuid.UUID, request: Request):
    form = await verified_form(request, str(call_id))
    async with AsyncSessionLocal() as db:
        call = await bound_call(db, call_id, form)
        duration = form.get("Duration")
        try:
            duration = int(duration) if duration is not None else None
        except (TypeError, ValueError):
            duration = None
        await apply_status(db, call, callback_status(form), duration)
        terminal = call.status in TERMINAL
    if terminal:
        try:
            from app.workers.vobiz_tasks import process_vobiz_post_call
            process_vobiz_post_call.delay(str(call_id))
        except Exception as exc:
            # Periodic sweep recovers broker outages from the durable call row.
            logger.warning("vobiz_post_call_enqueue_failed", call_id=str(call_id), error_class=type(exc).__name__)
    return {"ok": True}


async def execute_tool(call_id, name, arguments):
    """Fresh transaction and server-bound identities; never accept model-supplied IDs."""
    from app.voice_pipeline.agent_tools import AgentToolExecutor, resolve_meeting_start
    async with AsyncSessionLocal() as db:
        call = await load_call(db, call_id)
        if call is None or call.status not in ACTIVE:
            return {"ok":False, "reason":"call is no longer active"}
        lead = (await db.execute(select(Lead).where(Lead.id == call.lead_id, Lead.tenant_id == call.tenant_id))).scalar_one_or_none()
        rules = (await db.execute(select(TenantBusinessRules).where(TenantBusinessRules.tenant_id == call.tenant_id))).scalar_one_or_none()
        state = (await db.execute(select(LeadCallState).where(LeadCallState.lead_id == call.lead_id, LeadCallState.tenant_id == call.tenant_id))).scalar_one_or_none()
        if lead is None or rules is None or state is None:
            return {"ok":False, "reason":"linked lead and scheduling settings are required"}
        allowed = {"check_calendar":{"day","duration_minutes"}, "book_meeting":{"start_iso","duration_minutes","title"}, "schedule_callback":{"callback_at_iso","reason"}}
        if name not in allowed or set(arguments) - allowed[name]:
            return {"ok":False, "reason":"invalid tool arguments"}
        if name == "schedule_callback":
            from datetime import datetime, timezone
            try:
                when = resolve_meeting_start(arguments["callback_at_iso"], rules.timezone)
                if when <= datetime.now(timezone.utc):
                    raise ValueError()
                arguments = {**arguments, "callback_at_iso":when.isoformat()}
            except (KeyError, ValueError):
                return {"scheduled":False, "reason":"a future unambiguous callback slot is required"}
        executor = AgentToolExecutor(db, call.tenant_id, lead, state, rules, call.id)
        result = await executor.execute(name, arguments)
        await db.commit()
        if name == "check_calendar":
            result.update(timezone=rules.timezone, duration_minutes=arguments.get("duration_minutes",30))
        return result


@router.websocket("/stream/{call_id}")
async def stream(websocket: WebSocket, call_id: uuid.UUID):
    from app.voice_pipeline.vobiz_stream import validate_vobiz_start
    from app.providers.telephony.factory import get_telephony_provider
    from app.providers.voice.groq_adapters import GroqWhisperSTTProcessor, GroqStreamingLLMProcessor
    from app.voice_pipeline.plivo_stream import build_plivo_pipeline, greeting_for_language, initial_call_language
    from pipecat.frames.frames import TTSSpeakFrame
    from pipecat.pipeline.worker import PipelineWorker, PipelineParams
    from pipecat.workers.runner import WorkerRunner
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketTransport, FastAPIWebsocketParams
    if not verify_token(websocket.query_params.get("token"), call_id, "stream"):
        await websocket.close(code=1008)
        return
    async with AsyncSessionLocal() as db:
        call = await load_call(db, call_id)
        if call is None or call.status not in ACTIVE or not call.provider_call_id:
            await websocket.close(code=1008)
            return
        tenant = await db.get(Tenant, call.tenant_id)
        lead = (await db.execute(select(Lead).where(Lead.id == call.lead_id, Lead.tenant_id == call.tenant_id))).scalar_one_or_none()
        snapshot = SimpleNamespace(id=call.id, tenant_id=call.tenant_id, lead_id=call.lead_id)
        provider_id, direction = call.provider_call_id, call.direction
        lead_name = lead.name if lead and direction == "outbound" else ""
        profile = voice_profile_for_tenant(call.tenant_id, tenant.name if tenant else None)
    redis = get_redis()
    lease_key, owner = f"vobiz:stream:{call_id}", str(uuid.uuid4())
    if not await redis.set(lease_key, owner, nx=True, ex=60):
        await websocket.close(code=1008)
        return
    capture, runner_task, lease_task = None, None, None
    async def renew():
        while True:
            await asyncio.sleep(20)
            if not await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('expire',KEYS[1],60) else return 0 end", 1, lease_key, owner):
                raise RuntimeError("Vobiz stream ownership lost")
    try:
        await websocket.accept()
        async with asyncio.timeout(10):
            for _ in range(4):
                event = await websocket.receive_json()
                if isinstance(event, dict) and event.get("event") == "start":
                    break
            serializer = validate_vobiz_start(event, provider_id, local_call_id=str(call_id))
        voices = getattr(websocket.app.state, "piper_voices", None)
        if not getattr(websocket.app.state, "piper_ready", False) or not voices:
            raise RuntimeError("Piper is not ready")
        async def grounding(query):
            # Read-only reuse of the established tenant-scoped RAG; no Plivo transport involved.
            from app.api.v1.plivo import _retrieve_plivo_grounded_context
            return await _retrieve_plivo_grounded_context(snapshot, str(call_id), query)
        async def active():
            async with AsyncSessionLocal() as db:
                current = await load_call(db, call_id)
                return current is not None and current.status in ACTIVE
        async def hangup(reason):
            if await active():
                await get_telephony_provider("vobiz").hangup(provider_call_id=provider_id)
        async def check_calendar(**kwargs):
            return await execute_tool(call_id, "check_calendar", kwargs)
        async def book_meeting(**kwargs):
            return await execute_tool(call_id, "book_meeting", kwargs)
        async def schedule_callback(**kwargs):
            return await execute_tool(call_id, "schedule_callback", kwargs)
        transport = FastAPIWebsocketTransport(websocket, params=FastAPIWebsocketParams(
            serializer=serializer, audio_in_enabled=True, audio_out_enabled=True,
            audio_in_sample_rate=16000, audio_out_sample_rate=16000, add_wav_header=False))
        language = initial_call_language(direction, settings.PIPER_DEFAULT_LANG)
        pipeline, _, llm, tts, capture = build_plivo_pipeline(transport, call_id=str(call_id),
            piper_voices=voices, language=language, agent_name=profile["agent_name"],
            agent_gender=profile["gender"], company_name=profile["company_name"],
            spoken_company_name=profile["spoken_company_name"], lead_name=lead_name, direction=direction,
            stt_processor=GroqWhisperSTTProcessor(call_id=str(call_id)),
            llm_processor=GroqStreamingLLMProcessor(call_id=str(call_id)),
            schedule_callback_handler=schedule_callback, check_calendar_handler=check_calendar,
            book_meeting_handler=book_meeting, hangup_handler=hangup, grounding_provider=grounding,
            transcript_persistor=lambda turns:persist_turns(call_id, turns),
            audio_serializer=serializer, call_active_handler=active)
        worker = PipelineWorker(pipeline, params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=16000),
            conversation_id=str(call_id), cancel_on_idle_timeout=False, idle_timeout_secs=60.0)
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(worker)
        runner_task = asyncio.create_task(runner.run())
        lease_task = asyncio.create_task(renew())
        greeting = greeting_for_language(language, agent_name=profile["agent_name"], company_name=profile["company_name"],
            spoken_company_name=profile["spoken_company_name"], gender=profile["gender"], lead_name=lead_name, direction=direction)
        llm.record_initial_greeting(greeting)
        tts.protect_initial_greeting(max(1.0, min(8.0, len(greeting.split()) / 3.0)))
        await worker.queue_frame(TTSSpeakFrame(greeting, append_to_context=False))
        logger.info("vobiz_stream_started", call_id=str(call_id), sample_rate=serializer.sample_rate, encoding=serializer.encoding)
        done, _ = await asyncio.wait({runner_task, lease_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except Exception as exc:
        logger.warning("vobiz_stream_failed", call_id=str(call_id), error_class=type(exc).__name__)
    finally:
        for task in (runner_task, lease_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if capture is not None:
            try:
                await persist_turns(call_id, capture.segments)
            except Exception as exc:
                logger.error("vobiz_checkpoint_flush_failed", call_id=str(call_id), error_class=type(exc).__name__)
        await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, lease_key, owner)
        with contextlib.suppress(Exception):
            await websocket.close()
