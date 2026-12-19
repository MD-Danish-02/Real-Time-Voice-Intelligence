"""Independent opt-in Vobiz settings; existing Plivo settings are not changed."""
from typing import Literal
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class VobizSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env.vobiz", extra="ignore")
    VOICE_TELEPHONY_PROVIDER: Literal["", "plivo", "vobiz"] = ""
    VOBIZ_AUTH_ID: str = ""
    VOBIZ_AUTH_TOKEN: SecretStr = SecretStr("")
    VOBIZ_CALLER_ID: str = ""
    VOBIZ_PUBLIC_URL: str = ""


vobiz_settings = VobizSettings()


def active_telephony_provider(default: str) -> str:
    return vobiz_settings.VOICE_TELEPHONY_PROVIDER or default


def vobiz_readiness(public_url: str) -> str | None:
    from urllib.parse import urlsplit
    import ipaddress
    try:
        parsed = urlsplit(vobiz_settings.VOBIZ_PUBLIC_URL or public_url)
        _ = parsed.port
    except ValueError:
        return "Vobiz requires a public HTTPS callback origin."
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        return "Vobiz requires a public HTTPS callback origin."
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return "Vobiz requires a public HTTPS callback origin."
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return "Vobiz requires a public HTTPS callback origin."
    if not (vobiz_settings.VOBIZ_AUTH_ID and vobiz_settings.VOBIZ_AUTH_TOKEN.get_secret_value() and vobiz_settings.VOBIZ_CALLER_ID):
        return "Vobiz Auth ID, Auth Token and caller ID are required."
    return None
