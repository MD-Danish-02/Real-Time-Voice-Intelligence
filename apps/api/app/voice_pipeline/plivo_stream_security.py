"""Shared Redis-backed replay and per-call lease controls for Plivo streams."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Any, Optional

from app.core.redis import get_redis


# Plivo documents the V3 nonce as unique per request but does not define a
# validity window. Retain it longer than any expected call/session lifetime.
PLIVO_NONCE_TTL_SECONDS = 24 * 60 * 60
CALL_MAPPING_TTL_SECONDS = 24 * 60 * 60
STREAM_CLAIM_TTL_SECONDS = 180
STREAM_CLAIM_RENEW_INTERVAL_SECONDS = 45

_NONCE_KEY = "voxai:plivo_stream:nonce:{}"
_CALL_MAPPING_KEY = "voxai:plivo_stream:call_mapping:{}"
_STREAM_CLAIM_KEY = "voxai:plivo_stream:claim:{}"
_PROVIDER_CALL_KEY = "voxai:plivo_stream:provider_call:{}"

_BIND_CALL_MAPPING = """
local by_call = redis.call('GET', KEYS[1])
local by_provider = redis.call('GET', KEYS[2])
if by_call and by_call ~= ARGV[1] then return 0 end
if by_provider and by_provider ~= ARGV[2] then return 0 end
if not by_call then redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3]) end
if not by_provider then redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3]) end
return 1
"""

_RENEW_IF_OWNER = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_IF_OWNER = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class StreamClaim:
    call_id: str
    owner_token: str


def get_plivo_stream_state() -> "PlivoStreamState":
    """Use the application's shared Redis client; no process-local fallback."""
    return PlivoStreamState(get_redis())


class PlivoStreamState:
    def __init__(self, redis_client: Any):
        self.redis = redis_client

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    async def consume_nonce(self, nonce: str) -> bool:
        """Atomically consume a Plivo nonce once; Redis errors deliberately propagate."""
        if not isinstance(nonce, str) or not nonce or len(nonce) > 512:
            return False
        result = await self.redis.set(
            _NONCE_KEY.format(self._digest(nonce)),
            "1",
            nx=True,
            ex=PLIVO_NONCE_TTL_SECONDS,
        )
        return bool(result)

    async def bind_provider_call(
        self, *, provider_call_id: str, request_uuid: str, call_id: str
    ) -> bool:
        """Bind Plivo CallUUID to the authenticated persisted request/call mapping."""
        if not provider_call_id or not request_uuid or not call_id:
            return False
        key = _CALL_MAPPING_KEY.format(call_id)
        encoded = json.dumps(
            {
                "call_id": call_id,
                "provider_call_id": provider_call_id,
                "request_uuid": request_uuid,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        provider_key = _PROVIDER_CALL_KEY.format(self._digest(provider_call_id))
        provider_mapping = json.dumps(
            {"call_id": call_id, "request_uuid": request_uuid},
            sort_keys=True,
            separators=(",", ":"),
        )
        result = await self.redis.eval(
            _BIND_CALL_MAPPING,
            2,
            key,
            provider_key,
            encoded,
            provider_mapping,
            CALL_MAPPING_TTL_SECONDS,
        )
        return bool(result)

    async def verify_provider_call(
        self, *, provider_call_id: str, request_uuid: Optional[str], call_id: str
    ) -> bool:
        if not provider_call_id or not request_uuid or not call_id:
            return False
        encoded, provider_encoded = await self.redis.mget(
            _CALL_MAPPING_KEY.format(call_id),
            _PROVIDER_CALL_KEY.format(self._digest(provider_call_id)),
        )
        if not encoded or not provider_encoded:
            return False
        try:
            mapping = json.loads(encoded)
            provider_mapping = json.loads(provider_encoded)
        except (TypeError, json.JSONDecodeError):
            return False
        return (
            isinstance(mapping, dict)
            and hmac.compare_digest(str(mapping.get("call_id", "")), call_id)
            and hmac.compare_digest(str(mapping.get("provider_call_id", "")), provider_call_id)
            and hmac.compare_digest(str(mapping.get("request_uuid", "")), request_uuid)
            and isinstance(provider_mapping, dict)
            and hmac.compare_digest(str(provider_mapping.get("call_id", "")), call_id)
            and hmac.compare_digest(str(provider_mapping.get("request_uuid", "")), request_uuid)
        )

    async def claim_call(self, call_id: str) -> Optional[StreamClaim]:
        """Acquire an expiring atomic lease; return None when another stream owns it."""
        if not call_id:
            return None
        claim = StreamClaim(call_id=call_id, owner_token=secrets.token_urlsafe(32))
        acquired = await self.redis.set(
            _STREAM_CLAIM_KEY.format(call_id),
            claim.owner_token,
            nx=True,
            ex=STREAM_CLAIM_TTL_SECONDS,
        )
        return claim if acquired else None

    async def renew_claim(self, claim: StreamClaim) -> bool:
        result = await self.redis.eval(
            _RENEW_IF_OWNER,
            1,
            _STREAM_CLAIM_KEY.format(claim.call_id),
            claim.owner_token,
            STREAM_CLAIM_TTL_SECONDS,
        )
        return bool(result)

    async def release_claim(self, claim: StreamClaim) -> bool:
        """Delete only if this lease still belongs to the current session."""
        result = await self.redis.eval(
            _RELEASE_IF_OWNER,
            1,
            _STREAM_CLAIM_KEY.format(claim.call_id),
            claim.owner_token,
        )
        return bool(result)
