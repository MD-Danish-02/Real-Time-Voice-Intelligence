"""Vobiz-specific HMAC callbacks and expiring, call-bound stream tokens."""
import base64
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit
from jose import jwt, JWTError
from app.core.config import settings
from app.core.vobiz_config import vobiz_settings


def callback_token(call_id, purpose="callback"):
    return jwt.encode({"sub":str(call_id),"aud":f"vobiz:{purpose}","exp":datetime.now(timezone.utc)+timedelta(hours=2)}, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def verify_token(value, call_id, purpose="callback"):
    try:
        payload = jwt.decode(value or "", settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM], audience=f"vobiz:{purpose}")
        return hmac.compare_digest(str(payload.get("sub", "")), str(call_id))
    except (JWTError, TypeError, ValueError):
        return False


def verify_vobiz_callback(url, headers, form):
    token = vobiz_settings.VOBIZ_AUTH_TOKEN.get_secret_value()
    if not token:
        return False
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme,parts.netloc,parts.path,"",""))
    headers = {key.lower():value for key,value in headers.items()}
    message = base + "&".join(f"{key}={form[key]}" for key in sorted(form))
    v1 = base64.b64encode(hmac.new(token.encode(),message.encode(),hashlib.sha1).digest()).decode()
    if not hmac.compare_digest(v1, headers.get("x-vobiz-signature", "")):
        return False
    for version,separator in (("v3","."),("v2","")):
        nonce = headers.get(f"x-vobiz-signature-{version}-nonce", "")
        received = headers.get(f"x-vobiz-signature-{version}", "")
        expected = base64.b64encode(hmac.new(token.encode(),(base+separator+nonce).encode(),hashlib.sha256).digest()).decode()
        if nonce and hmac.compare_digest(expected,received):
            return True
    return False
