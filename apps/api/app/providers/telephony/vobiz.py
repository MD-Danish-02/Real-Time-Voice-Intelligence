"""Vobiz Voice API adapter. No SDK, provider fallback, or dial retries."""
from urllib.parse import urlsplit
import httpx
from app.core.vobiz_config import vobiz_settings
from app.providers.telephony.base import TelephonyProvider, TelephonyProviderError, DialResult, CallStatusResult


class VobizAPIError(TelephonyProviderError):
    def __init__(self, status_code):
        self.status_code = status_code
        reason = " Payment required; check Vobiz billing." if status_code == 402 else ""
        super().__init__(f"Vobiz request failed (HTTP {status_code}).{reason}", retryable=status_code >= 500)


class VobizTelephonyProvider(TelephonyProvider):
    provider_name = "vobiz"

    async def _request(self, method, path, **kwargs):
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
                response = await client.request(method, f"https://api.vobiz.ai/api/v1/Account/{vobiz_settings.VOBIZ_AUTH_ID}/{path}", headers={
                    "X-Auth-ID": vobiz_settings.VOBIZ_AUTH_ID,
                    "X-Auth-Token": vobiz_settings.VOBIZ_AUTH_TOKEN.get_secret_value(),
                }, **kwargs)
        except httpx.HTTPError:
            # Never retry a non-idempotent dial after an ambiguous network failure.
            # The durable submission marker retains the global call reservation.
            raise RuntimeError("Vobiz transport outcome is unknown; provider reconciliation required") from None
        if response.status_code >= 400:
            raise VobizAPIError(response.status_code)
        try:
            result = response.json() if response.content else {}
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except ValueError:
            raise RuntimeError("Vobiz response shape is unknown; provider reconciliation required") from None

    async def dial(self, *, to_number, from_number, webhook_url, metadata=None):
        from app.core.vobiz_security import callback_token
        call_id = str((metadata or {}).get("call_id") or "")
        if not call_id:
            raise TelephonyProviderError("Vobiz call_id is required", retryable=False)
        parsed = urlsplit(vobiz_settings.VOBIZ_PUBLIC_URL or webhook_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        prefix = f"{origin}/api/v1/vobiz"
        token = callback_token(call_id)
        result = await self._request("POST", "Call/", json={
            "from": from_number or vobiz_settings.VOBIZ_CALLER_ID, "to": to_number,
            "answer_url": f"{prefix}/answer/{call_id}?token={token}", "answer_method": "POST",
            "ring_url": f"{prefix}/status/{call_id}?token={token}",
            "hangup_url": f"{prefix}/status/{call_id}?token={token}", "hangup_method": "POST",
            "time_limit": 3600,
        })
        request_id = result.get("request_uuid")
        if not isinstance(request_id, str) or not request_id:
            raise RuntimeError("Vobiz returned no call identifier; reconcile before retrying")
        return DialResult(request_id, "queued", result)

    async def hangup(self, *, provider_call_id):
        await self._request("DELETE", f"Call/{provider_call_id}/")

    async def transfer(self, *, provider_call_id, destination):
        raise TelephonyProviderError("Vobiz transfer is not enabled", retryable=False)

    async def get_call(self, *, provider_call_id):
        try:
            result = await self._request("GET", f"Call/{provider_call_id}/", params={"status":"live"})
        except VobizAPIError as exc:
            if exc.status_code != 404:
                raise
            # Missing live call alone is NOT terminal evidence. Require a finalized CDR.
            result = await self._request("GET", f"Call/{provider_call_id}/")
        if result.get("call_uuid", provider_call_id) != provider_call_id:
            raise RuntimeError("Vobiz returned a mismatched call identifier")
        value = str(result.get("call_status") or result.get("call_state") or "").lower()
        status = {"in-progress":"in_progress", "no-answer":"no_answer", "answer":"in_progress", "disconnected":"completed"}.get(value, value)
        if result.get("end_time"):
            status = "completed" if result.get("answer_time") else "failed"
        try:
            duration = max(0, int(result["call_duration"])) if result.get("call_duration") is not None else None
        except (TypeError, ValueError):
            duration = None
        return CallStatusResult(provider_call_id, status or "unknown", duration, None, result)

    def parse_inbound_webhook(self, *, headers, body):
        return {"provider_call_id":body.get("CallUUID"), "from_number":body.get("From"), "to_number":body.get("To"), "direction":"inbound"}

    async def health_check(self):
        from app.core.vobiz_config import vobiz_readiness
        return vobiz_readiness(vobiz_settings.VOBIZ_PUBLIC_URL) is None
