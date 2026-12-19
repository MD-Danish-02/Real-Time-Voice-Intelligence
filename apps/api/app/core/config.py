"""
Central application settings. All values are loaded from environment
variables (see .env.example at the repo root). Nothing here should ever
contain a real secret - defaults are safe for local development only.
"""
from functools import lru_cache
import json
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Core ---
    APP_NAME: str = "VVnT SeQuor Voice"
    ENV: str = "development"  # development | staging | production
    APP_ENV: str = ""  # optional deployment environment alias; production takes precedence
    LOCAL_BYPASS_CALL_LIMITS: bool = False
    LOCAL_BYPASS_AUTO_OUTBOUND_DAILY_LIMIT: bool = False
    # Global automatic dial limit, independent of tenant retry rules.
    AUTO_OUTBOUND_CALLS_PER_DAY: int = Field(default=2, ge=1, le=3)
    BYPASS_CALLING_HOURS_FOR_TESTING: bool = False
    BYPASS_ACTIVE_CALL_LOCK_FOR_TESTING: bool = False
    DEBUG: bool = True
    API_V1_PREFIX: str = "/api/v1"
    FRONTEND_URL: str = "http://localhost:3000"
    BACKEND_URL: str = "http://localhost:8001"

    # --- Database ---
    DATABASE_URL: str = "postgresql+psycopg2://voxai:voxai@postgres:5432/voxai"
    ASYNC_DATABASE_URL: str = "postgresql+asyncpg://voxai:voxai@postgres:5432/voxai"

    # --- Redis / Queue ---
    REDIS_URL: str = "redis://redis:6379/0"
    CELERY_BROKER_URL: str = "redis://redis:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://redis:6379/2"

    # --- Security ---
    JWT_SECRET: str = "CHANGE_ME_DEV_ONLY"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 14
    AUTH_REFRESH_COOKIE_NAME: str = "voxai_refresh"
    AUTH_REFRESH_COOKIE_SECURE: bool = False  # set true behind HTTPS
    AUTH_REFRESH_COOKIE_SAMESITE: str = "lax"
    AUTH_REFRESH_COOKIE_DOMAIN: str = ""
    ENCRYPTION_KEY: str = "CHANGE_ME_32_BYTE_KEY_DEV_ONLY!!"
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 30

    # --- Email ---
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_USE_STARTTLS: bool = True
    SMTP_TIMEOUT_SECONDS: int = 10
    SALES_EMAIL_NOTIFICATIONS_ENABLED: bool = False
    SALES_EMAIL_RECIPIENTS: str = ""
    SALES_EMAIL_SUBJECT_PREFIX: str = "VVnT SeQuor"
    SALES_EMAIL_INTERESTED_SUBJECT: str = "New interested lead"
    SALES_EMAIL_MEETING_BOOKED_SUBJECT: str = "Meeting booked"

    # --- Rate limiting ---
    RATE_LIMIT_AUTH_PER_MINUTE: int = 10
    RATE_LIMIT_API_PER_MINUTE: int = 120

    # --- Demo / seed ---
    ALLOW_DEMO_SEED: bool = False  # opt in explicitly for local demo/test environments

    # Public signup creates a tenant and grants its first account OWNER privileges.
    # Disable that path for this single-company deployment; tenant-admin invitations
    # continue to use the existing tenant-scoped user routes.
    SINGLE_COMPANY_MODE: bool = True

    # --- Provider mode ---
    # "mock" uses local, deterministic fake providers for development/testing.
    # "live" requires real credentials below.
    CRM_PROVIDER_MODE: str = "mock"
    TELEPHONY_PROVIDER_MODE: str = "mock"
    CALENDAR_PROVIDER_MODE: str = "mock"
    WHATSAPP_PROVIDER_MODE: str = "mock"
    KNOWLEDGE_EMBEDDING_MODE: str = "local"  # local (hashing, no ML deps) | sentence_transformers
    STT_PROVIDER_MODE: str = "mock"
    LLM_PROVIDER_MODE: str = "mock"
    TTS_PROVIDER_MODE: str = "piper"

    # Plivo bidirectional stream migration. Keep disabled until callback ingress
    # and a controlled protocol validation are explicitly enabled.
    PLIVO_STREAMING_ENABLED: bool = False
    # Allows only the app-generated, call-bound URL HMAC when local Plivo
    # development upgrades omit all provider V3 signature headers. Never use
    # this in staging or production; provider verification remains mandatory.
    PLIVO_STREAM_ALLOW_INTERNAL_SIGNATURE_IN_DEVELOPMENT: bool = False
    PLIVO_STREAM_STT_MODE: str = "mock"
    PLIVO_STREAM_LLM_MODE: str = "mock"
    # Trusted deployment-configured factories use ``package.module:factory``.
    # Empty defaults intentionally prevent protocol mocks from being used on live calls.
    PLIVO_STREAM_STT_ADAPTER: str = ""
    PLIVO_STREAM_LLM_ADAPTER: str = ""
    # Explicit opt-in: configured Groq stream adapters send caller audio/text to Groq.
    PLIVO_STREAM_USE_HOSTED_STT: bool = False
    PLIVO_STREAM_USE_HOSTED_LLM: bool = False

    # --- LLM ---
    GROQ_API_KEY: str = ""
    # Optional comma-separated server-side failover pool; never expose values to prompts/logs.
    GROQ_API_KEYS: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    GROQ_FALLBACK_MODEL: str = ""
    GROQ_CONTEXT_TOKEN_BUDGET: int = 6000
    GROQ_STT_MODEL: str = "whisper-large-v3"

    # --- STT / TTS ---
    FASTER_WHISPER_MODEL: str = "base"
    STT_LANGUAGE: str = "auto"  # auto | hi | en
    # Optional comma-separated Whisper vocabulary; tenant and lead names are added per call.
    GROQ_STT_CONTEXT_HINTS: str = (
        "VVnT SeQuor, VVnT Sequor, vvntsequor.in, DPDPA, ISO 27001, ISO 27701, "
        "SOC 2, hiring, meeting"
    )
    TTS_PROVIDER_NAME: str = "piper"
    TTS_API_KEY: str = ""
    CHATTERBOX_BASE_URL: str = ""
    CHATTERBOX_VOICE_ID: str = "riya"
    CHATTERBOX_DEVICE: str = "cpu"
    INDICF5_BASE_URL: str = ""
    PIPER_VOICE_DIR: str = "/opt/piper/voices"
    PIPER_HINDI_VOICE: str = "hi_IN-priyamvada-medium"
    PIPER_ENGLISH_VOICE: str = "en_US-kristin-medium"
    PIPER_DEFAULT_LANG: str = "hi"
    # Single-company deployment identity defaults; per-tenant profile overrides
    # remain available for compatibility without changing tenant/auth scoping.
    VOICE_AGENT_NAME: str = "Riya"
    VOICE_AGENT_GENDER: str = "female"  # female | male; used for Hindi agreement
    VOICE_COMPANY_NAME: str = "VVnT SeQuor"
    VOICE_AGENT_PROFILES_JSON: str = "{}"

    # --- Telephony providers ---
    PLIVO_AUTH_ID: str = ""
    PLIVO_AUTH_TOKEN: str = ""
    # Optional main-account override for Ma-V2/Ma-V3. In this project's
    # single-account setup, PLIVO_AUTH_TOKEN is the main account token when
    # this override is unset. Configure this explicitly if using subaccounts.
    PLIVO_MAIN_AUTH_TOKEN: str = ""
    PLIVO_CALLER_ID: str = ""

    # --- CRM providers (OAuth app credentials) ---
    HUBSPOT_CLIENT_ID: str = ""
    HUBSPOT_CLIENT_SECRET: str = ""
    HUBSPOT_REDIRECT_URI: str = "http://localhost:8001/api/v1/crm/oauth/hubspot/callback"
    SALESFORCE_CLIENT_ID: str = ""
    SALESFORCE_CLIENT_SECRET: str = ""
    SALESFORCE_REDIRECT_URI: str = "http://localhost:8001/api/v1/crm/oauth/salesforce/callback"
    ZOHO_CLIENT_ID: str = ""
    ZOHO_CLIENT_SECRET: str = ""
    ZOHO_REDIRECT_URI: str = "http://localhost:8001/api/v1/crm/oauth/zoho/callback"
    PIPEDRIVE_CLIENT_ID: str = ""
    PIPEDRIVE_CLIENT_SECRET: str = ""
    PIPEDRIVE_REDIRECT_URI: str = "http://localhost:8001/api/v1/crm/oauth/pipedrive/callback"

    # --- Google Calendar ---
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8001/api/v1/integrations/google/callback"
    GOOGLE_SHEETS_REDIRECT_URI: str = "http://localhost:8001/api/v1/crm/oauth/google_sheets/callback"

    # --- WhatsApp ---
    WHATSAPP_PROVIDER: str = "meta_cloud_api"
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "CHANGE_ME"
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_INTERESTED_TEMPLATE_NAME: str = ""
    WHATSAPP_MEETING_BOOKED_TEMPLATE_NAME: str = ""
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en_US"
    WHATSAPP_NOTIFY_ON_INTERESTED: bool = True
    WHATSAPP_NOTIFY_ON_MEETING_BOOKED: bool = True

    # --- Object storage (S3-compatible) ---
    S3_ENDPOINT_URL: str = ""
    S3_ACCESS_KEY: str = "voxai"
    S3_SECRET_KEY: str = "CHANGE_ME"
    S3_BUCKET: str = "voxai-media"
    S3_REGION: str = "us-east-1"

    CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://100.80.145.109:3000"]


@lru_cache
def get_settings() -> "Settings":
    return Settings()


settings = get_settings()


@lru_cache(maxsize=8)
def _voice_profiles_from_json(raw_profiles: str) -> dict:
    """Parse immutable deployment profile config once per distinct setting value."""
    try:
        parsed = json.loads(raw_profiles or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def voice_profile_for_tenant(tenant_id: object, tenant_name: str | None) -> dict[str, str]:
    """Resolve the VVnT deployment default with optional tenant-local overrides."""
    profiles = _voice_profiles_from_json(settings.VOICE_AGENT_PROFILES_JSON)
    configured = profiles.get(str(tenant_id), {}) if tenant_id is not None else {}
    if not configured and settings.SINGLE_COMPANY_MODE:
        configured = profiles.get("default", {})
    if not isinstance(configured, dict):
        configured = {}

    def value(key: str, fallback: str, limit: int = 120) -> str:
        candidate = configured.get(key)
        if not isinstance(candidate, str):
            return fallback
        candidate = candidate.strip()
        return candidate[:limit] if candidate else fallback

    gender = value("gender", settings.VOICE_AGENT_GENDER or "female", 12).lower()
    if gender not in {"female", "male"}:
        gender = "female"
    company = value(
        "company_name",
        (settings.VOICE_COMPANY_NAME or tenant_name or "VVnT SeQuor").strip(),
        120,
    )
    return {
        "agent_name": value("agent_name", settings.VOICE_AGENT_NAME or "Riya", 60),
        "gender": gender,
        "company_name": company,
        "spoken_company_name": value("spoken_company_name", company, 120),
    }


_NON_PRODUCTION_ENVIRONMENTS = frozenset({"development", "staging", "test", "testing"})


def is_nonproduction_environment() -> bool:
    """Return true only when every configured environment label is explicitly non-production."""
    environments = [settings.ENV.strip().lower()]
    if settings.APP_ENV.strip():
        environments.append(settings.APP_ENV.strip().lower())
    return all(environment in _NON_PRODUCTION_ENVIRONMENTS for environment in environments)
