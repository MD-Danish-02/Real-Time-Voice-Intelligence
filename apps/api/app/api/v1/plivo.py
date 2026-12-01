"""
Plivo webhook endpoints for answer_url (Plivo XML) and status callbacks.
"""
import hmac
import hashlib
import base64
import json
import uuid
import time
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from sqlalchemy import select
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
from app.models.call import Call, CallAnalysis, CallEvent
from app.models.enums import CallStatus
from app.models.lead import Lead, LeadCallState
from app.models.scheduling import Callback
from app.models.tenant import Tenant, TenantBusinessRules
from app.voice_pipeline.plivo_stream_security import get_plivo_stream_state

logger = get_logger("plivo.webhooks")

router = APIRouter(prefix="/plivo", tags=["plivo"])


async def _retrieve_plivo_grounded_context(call: Call, call_id: str, query: str) -> dict:
    """Load optional call context and retrieve knowledge scoped to the call tenant."""
    started_at = time.perf_counter()
    call_context: dict = {}
    lead_context_status = "not_linked" if not call.lead_id else "unavailable"

    # Context is optional and isolated from retrieval. A failed lead lookup
    # must not poison the session used for tenant-scoped knowledge search.
    try:
        async with AsyncSessionLocal() as context_db:
            try:
                tenant = (await context_db.execute(
                    select(Tenant).where(Tenant.id == call.tenant_id)
                )).scalar_one_or_none()
                if tenant is not None:
                    call_context["company_name"] = tenant.name
            except Exception as exc:
                logger.warning(
                    "plivo_grounding_tenant_context_failed",
                    call_id=call_id,
                    error_type=type(exc).__name__,
                )
                try:
                    await context_db.rollback()
                except Exception:
                    pass

            if call.lead_id:
                try:
                    lead = (await context_db.execute(
                        select(Lead).where(
                            Lead.id == call.lead_id,
                            Lead.tenant_id == call.tenant_id,
                        )
                    )).scalar_one_or_none()
                    lead_context_status = "available" if lead is not None else "not_found"
                    if lead is not None:
                        call_context["lead"] = {
                            "name": lead.name,
                            "company": lead.company,
                            "crm_status": lead.crm_status,
                        }
                except Exception as exc:
                    lead_context_status = "failed"
                    logger.warning(
                        "plivo_grounding_lead_context_failed",
                        call_id=call_id,
                        error_type=type(exc).__name__,
                    )
                    try:
                        await context_db.rollback()
                    except Exception:
                        pass
    except Exception as exc:
        lead_context_status = "failed" if call.lead_id else "not_linked"
        logger.warning(
            "plivo_grounding_context_session_failed",
            call_id=call_id,
            error_type=type(exc).__name__,
        )

    try:
        from app.services.knowledge_service import search_knowledge
        async with AsyncSessionLocal() as knowledge_db:
            knowledge = await search_knowledge(
                knowledge_db, call.tenant_id, query, top_k=5
            )
    except Exception as exc:
        logger.warning(
            "plivo_knowledge_retrieval_failed",
            call_id=call_id,
            retrieval_stage="knowledge_search",
            error_type=type(exc).__name__,
            retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            retrieved_chunk_count=0,
            source_ids=[],
        )
        # Let Groq classify this as an infrastructure failure and fail closed.
        raise

    knowledge = knowledge or []
    evidence_status = "relevant_evidence" if knowledge else "no_relevant_evidence"
    source_ids = list(dict.fromkeys(
        str(item.get("document_id")) for item in knowledge
        if isinstance(item, dict) and item.get("document_id") is not None
    ))[:5]
    logger.info(
        "plivo_knowledge_retrieval_completed",
        call_id=call_id,
        evidence_status=evidence_status,
        lead_context_status=lead_context_status,
        retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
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


def _call_is_streamable(call: Call) -> bool:
    """Fail closed for terminal, queued, and unknown call states."""
    return getattr(call, "status", None) in _STREAMABLE_CALL_STATUSES


async def _persist_plivo_stream_transcript(call_id: str, segments: list[dict]) -> None:
    """Persist captured Pipecat text frames for the post-call task, without logging text."""
    call_uuid = uuid.UUID(call_id)
    async with AsyncSessionLocal() as db:
        call = (await db.execute(select(Call).where(Call.id == call_uuid))).scalar_one_or_none()
        if call is None:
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
        try:
            existing_segments = json.loads(event.payload_json or "[]")
            if not isinstance(existing_segments, list):
                existing_segments = []
        except (TypeError, json.JSONDecodeError):
            existing_segments = []
        event.payload_json = json.dumps(existing_segments + segments, ensure_ascii=False)
        await db.commit()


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


async def _schedule_plivo_callback(call_id: str, *, callback_at_iso: str, reason: str) -> dict:
    """Persist one validated, call-bound callback; reject ambiguous/invalid times safely."""
    try:
        requested_at = datetime.fromisoformat(callback_at_iso)
    except (TypeError, ValueError):
        return {"scheduled": False, "reason": "invalid callback time"}

    call_uuid = uuid.UUID(call_id)
    async with AsyncSessionLocal() as db:
        current_call = (await db.execute(
            select(Call).where(Call.id == call_uuid, Call.telephony_provider == "plivo").with_for_update()
        )).scalar_one_or_none()
        if current_call is None or not _call_is_streamable(current_call) or not current_call.lead_id:
            return {"scheduled": False, "reason": "call is not eligible for callback scheduling"}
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
        from app.voice_pipeline.plivo_stream import validate_start_event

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
                if call.lead_id is not None:
                    try:
                        lead_name = (await db.execute(
                            select(Lead.name).where(
                                Lead.id == call.lead_id,
                                Lead.tenant_id == tenant_id,
                            )
                        )).scalar_one_or_none()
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

        async def retrieve_grounded_context(query: str) -> dict:
            return await _retrieve_plivo_grounded_context(call, call_id, query)

        language = settings.PIPER_DEFAULT_LANG.strip().lower()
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
        pipeline, _, _, tts_service, transcript_capture = build_plivo_pipeline(
            transport,
            call_id=call_id,
            piper_voices=piper_voices,
            language=language,
            agent_name=voice_profile["agent_name"],
            agent_gender=voice_profile["gender"],
            company_name=voice_profile["company_name"],
            schedule_callback_handler=schedule_callback_action,
            hangup_handler=request_provider_hangup,
            grounding_provider=retrieve_grounded_context,
        )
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
        )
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
        if status == "completed":
            try:
                # Transcript persistence occurs during WebSocket cleanup. The
                # second trigger there covers the inverse callback/cleanup order.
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
    elif status:
        call.status = status
        await db.commit()
    
    return {"ok": True}
