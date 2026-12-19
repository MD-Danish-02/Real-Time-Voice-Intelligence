from contextlib import asynccontextmanager
import asyncio
import json
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from app.security.rate_limit import api_rate_limit_middleware

from app.api.v1 import api_router
from app.api.v1 import ws as ws_module
from app.core.config import settings
from app.core.errors import RequestIDMiddleware, register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.db.session import async_engine

REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "status"])
LATENCY = Histogram("http_request_seconds", "HTTP request latency", ["path"])


async def _warm_piper_in_background(app: FastAPI) -> None:
    logger = get_logger("app.startup")
    try:
        started_at = time.perf_counter()
        logger.info("plivo_stream_piper_warmup_started")
        from app.providers.voice.tts.piper import load_configured_voices, register_loaded_voices
        from app.voice_pipeline.plivo_stream import warmup_plivo_greetings

        model_started = time.perf_counter()
        voices = await asyncio.to_thread(load_configured_voices)
        model_ms = round((time.perf_counter() - model_started) * 1000, 1)
        app.state.piper_voices = voices
        register_loaded_voices({
            settings.PIPER_HINDI_VOICE: voices["hi"],
            settings.PIPER_ENGLISH_VOICE: voices["en"],
        })
        configured_identity = tuple(
            value for value in (settings.VOICE_AGENT_NAME, settings.VOICE_COMPANY_NAME)
            if isinstance(value, str) and value.strip()
        )
        greeting_results = await warmup_plivo_greetings(
            voices,
            proper_names=configured_identity,
            agent_name=settings.VOICE_AGENT_NAME or None,
            company_name=settings.VOICE_COMPANY_NAME or None,
            spoken_company_name=settings.VOICE_COMPANY_NAME or None,
            gender=settings.VOICE_AGENT_GENDER,
        )
        vad_started = time.perf_counter()
        from app.voice_pipeline.vad import warmup_silero_vad

        vad_runtime = await asyncio.to_thread(warmup_silero_vad)
        vad_ms = round((time.perf_counter() - vad_started) * 1000, 1)
        logger.info(
            "plivo_stream_vad_warmup_completed",
            runtime=vad_runtime,
            elapsed_ms=vad_ms,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        app.state.piper_ready = False
        logger.error("plivo_stream_piper_warmup_failed", error_type=type(exc).__name__)
    else:
        app.state.piper_ready = True
        logger.info(
            "plivo_stream_piper_warmup_completed",
            model_load_ms=model_ms,
            hi_greeting_synthesis_ms=round(greeting_results["hi"]["synthesis_ms"], 1),
            hi_mulaw_serialization_ms=round(greeting_results["hi"]["serialization_ms"], 1),
            hi_greeting_pcm_bytes=greeting_results["hi"]["audio_bytes"],
            en_greeting_synthesis_ms=round(greeting_results["en"]["synthesis_ms"], 1),
            en_mulaw_serialization_ms=round(greeting_results["en"]["serialization_ms"], 1),
            en_greeting_pcm_bytes=greeting_results["en"]["audio_bytes"],
            vad_warmup_ms=vad_ms,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000, 1),
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(settings.DEBUG)
    warmup_task = None
    if settings.PLIVO_STREAMING_ENABLED:
        if settings.PLIVO_STREAM_STT_MODE == "adapter" or settings.PLIVO_STREAM_LLM_MODE == "adapter":
            if (
                settings.PLIVO_STREAM_STT_MODE != "adapter"
                or settings.PLIVO_STREAM_LLM_MODE != "adapter"
                or ":" not in settings.PLIVO_STREAM_STT_ADAPTER
                or ":" not in settings.PLIVO_STREAM_LLM_ADAPTER
            ):
                raise RuntimeError("Both Plivo stream processor adapters must be configured as module:factory.")
            from app.voice_pipeline.plivo_stream import validate_stream_adapter_configuration

            validate_stream_adapter_configuration()
        elif settings.PLIVO_STREAM_STT_MODE != "mock" or settings.PLIVO_STREAM_LLM_MODE != "mock":
            raise RuntimeError("Plivo stream inference mode must be mock (protocol tests only) or adapter.")
        elif settings.PLIVO_STREAM_USE_HOSTED_STT or settings.PLIVO_STREAM_USE_HOSTED_LLM:
            raise RuntimeError("Hosted inference opt-in requires adapter mode for both Plivo stream stages.")
        if settings.TTS_PROVIDER_NAME != "piper":
            raise RuntimeError("Plivo streaming requires TTS_PROVIDER_NAME=piper.")
        app.state.piper_ready = False
        app.state.piper_voices = {}
    else:
        app.state.piper_ready = True
        app.state.piper_voices = {}
    if settings.ENV == "production":
        assert settings.JWT_SECRET != "CHANGE_ME_DEV_ONLY", "JWT_SECRET must be set in production"
        assert not settings.ALLOW_DEMO_SEED, "ALLOW_DEMO_SEED must be false in production"
        assert settings.AUTH_REFRESH_COOKIE_SECURE, "AUTH_REFRESH_COOKIE_SECURE must be true in production"
        assert settings.SMTP_HOST and settings.SMTP_FROM_EMAIL, "SMTP_HOST and SMTP_FROM_EMAIL must be configured in production"
        assert settings.SMTP_USE_STARTTLS, "SMTP_USE_STARTTLS must be true in production"
        for name in ("CRM", "TELEPHONY", "CALENDAR", "WHATSAPP", "STT", "LLM", "TTS"):
            assert getattr(settings, f"{name}_PROVIDER_MODE") != "mock", f"{name} mock provider not allowed in production"

    if settings.PLIVO_STREAMING_ENABLED:
        warmup_task = asyncio.create_task(_warm_piper_in_background(app))

    # Bind and serve health/API routes while CPU-bound model initialization runs
    # in a worker thread. /ready remains false until models and greetings are ready.
    try:
        yield
    finally:
        if warmup_task is not None:
            warmup_task.cancel()
            await asyncio.gather(warmup_task, return_exceptions=True)


app = FastAPI(title=settings.APP_NAME, version="1.0.0", lifespan=lifespan,
              description="VVnT SeQuor voice and customer engagement API.")
app.add_middleware(BaseHTTPMiddleware, dispatch=api_rate_limit_middleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
register_exception_handlers(app)


@app.middleware("http")
async def security_headers_mw(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(self), camera=()"
    if not settings.DEBUG:
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    return response


@app.middleware("http")
async def metrics_mw(request, call_next):
    with LATENCY.labels(request.url.path).time():
        response = await call_next(request)
    REQUESTS.labels(request.method, response.status_code).inc()
    return response


app.include_router(api_router, prefix=settings.API_V1_PREFIX)
app.include_router(ws_module.router)


@app.get("/health", tags=["ops"])
async def health():
    return {"status": "ok"}


@app.get("/ready", tags=["ops"])
async def ready():
    checks = {}
    try:
        async with asyncio.timeout(2):
            async with async_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:  # noqa: BLE001
        checks["database"] = False
    redis_client = None
    try:
        from redis.asyncio import Redis
        async with asyncio.timeout(2):
            redis_client = Redis.from_url(settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
            await redis_client.ping()
        checks["redis"] = True
    except Exception:  # noqa: BLE001
        checks["redis"] = False
    finally:
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:  # noqa: BLE001
                checks["redis"] = False
    checks["piper"] = bool(getattr(app.state, "piper_ready", not settings.PLIVO_STREAMING_ENABLED))
    ok = all(checks.values())
    return Response(status_code=200 if ok else 503, media_type="application/json",
                    content=json.dumps({"ready": ok, "checks": checks}))


@app.get("/metrics", tags=["ops"], include_in_schema=False)
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
