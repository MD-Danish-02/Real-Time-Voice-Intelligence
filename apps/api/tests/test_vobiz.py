"""Offline Vobiz contracts. No provider requests, database or real calls."""
import asyncio
import base64
import hashlib
import hmac
import json
import math
import struct
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from pydantic import SecretStr
from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame, InterruptionFrame, EndFrame
from app.core.vobiz_config import vobiz_settings, active_telephony_provider, vobiz_readiness
from app.core.vobiz_security import callback_token, verify_token, verify_vobiz_callback
from app.voice_pipeline.vobiz_stream import VobizFrameSerializer, validate_vobiz_start


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(vobiz_settings,"VOBIZ_AUTH_ID","synthetic")
    monkeypatch.setattr(vobiz_settings,"VOBIZ_AUTH_TOKEN",SecretStr("synthetic-test-secret"))
    monkeypatch.setattr(vobiz_settings,"VOBIZ_CALLER_ID","15555550100")
    monkeypatch.setattr(vobiz_settings,"VOBIZ_PUBLIC_URL","https://voice.example.test")


def signed(form, url="https://voice.example.test/api/v1/vobiz/status/test"):
    token = vobiz_settings.VOBIZ_AUTH_TOKEN.get_secret_value().encode()
    message = url + "&".join(f"{k}={form[k]}" for k in sorted(form))
    return {"X-Vobiz-Signature":base64.b64encode(hmac.new(token,message.encode(),hashlib.sha1).digest()).decode(),
        "X-Vobiz-Signature-V3-Nonce":"12345", "X-Vobiz-Signature-V3":base64.b64encode(hmac.new(token,(url+".12345").encode(),hashlib.sha256).digest()).decode()}


def test_vobiz_selection_is_explicit_and_has_no_fallback(monkeypatch):
    monkeypatch.setattr(vobiz_settings,"VOICE_TELEPHONY_PROVIDER","")
    assert active_telephony_provider("plivo") == "plivo"
    monkeypatch.setattr(vobiz_settings,"VOICE_TELEPHONY_PROVIDER","vobiz")
    assert active_telephony_provider("plivo") == "vobiz"
    monkeypatch.setattr(vobiz_settings,"VOBIZ_AUTH_TOKEN",SecretStr(""))
    assert vobiz_readiness("https://voice.example.test")
    assert active_telephony_provider("plivo") == "vobiz"


def test_callback_auth_requires_origin_and_parameter_signatures(configured):
    form = {"CallUUID":"synthetic", "Event":"Hangup"}
    headers = signed(form)
    url = "https://voice.example.test/api/v1/vobiz/status/test"
    assert verify_vobiz_callback(url, headers, form)
    assert not verify_vobiz_callback(url, headers, {**form,"Event":"Ring"})
    assert not verify_vobiz_callback(url, {"X-Vobiz-Signature":headers["X-Vobiz-Signature"]}, form)
    assert not verify_vobiz_callback(url+"/other", headers, form)


def test_stream_token_is_call_and_purpose_bound():
    token = callback_token("call-one", "stream")
    assert verify_token(token,"call-one","stream")
    assert not verify_token(token,"call-two","stream")
    assert not verify_token(token,"call-one","callback")


@pytest.mark.parametrize("event", [{}, {"event":"start","start":None},
    {"event":"start","start":{"callId":"wrong","streamId":"s"}},
    {"event":"start","start":{"callId":"c","streamId":"s","mediaFormat":None}}])
def test_start_rejects_wrong_call_and_malformed_shapes(event):
    with pytest.raises(ValueError):
        validate_vobiz_start(event,"c")


def test_vobiz_serializer_diagnostics_use_local_call_id():
    event = {"event":"start","start":{"callId":"provider-id","streamId":"stream-id",
        "mediaFormat":{"encoding":"audio/x-l16","sampleRate":16000}}}
    serializer = validate_vobiz_start(event,"provider-id",local_call_id="local-call-id")
    assert serializer.call_id == "local-call-id"
    assert serializer.stream_id == "stream-id"


@pytest.mark.asyncio
async def test_inbound_l16_network_order_and_outbound_little_endian():
    serializer = VobizFrameSerializer(call_id="c",stream_id="s")
    values = [1000,-2000,3000,-4000]*160
    network = struct.pack(">"+"h"*len(values),*values)
    event = {"event":"media","streamId":"s","media":{"chunk":1,"payload":base64.b64encode(network).decode()}}
    frame = await serializer.deserialize(json.dumps(event))
    assert isinstance(frame,InputAudioRawFrame)
    assert frame.sample_rate == 16000
    assert frame.audio == struct.pack("<"+"h"*len(values),*values)
    assert await serializer.deserialize(json.dumps(event)) is None
    payload = json.loads(await serializer.serialize(OutputAudioRawFrame(frame.audio,16000,1)))
    assert payload["event"] == "playAudio" and payload["streamId"] == "s"
    assert payload["media"]["sampleRate"] == 16000
    assert base64.b64decode(payload["media"]["payload"]) == frame.audio


@pytest.mark.asyncio
async def test_realistic_vobiz_20ms_media_frames_report_receive_counters():
    serializer = VobizFrameSerializer(call_id="call-test", stream_id="stream-test")
    samples = [1600, -1600] * 160  # 20 ms mono L16 at 16 kHz, network byte order
    packet = json.dumps({"sequenceNumber": 2, "event": "media", "streamId": "stream-test",
        "media": {"track": "inbound", "timestamp": "1778597597091", "chunk": 1,
                  "payload": base64.b64encode(struct.pack(">" + "h" * len(samples), *samples)).decode()}})
    frame = await serializer.deserialize(packet)
    assert isinstance(frame, InputAudioRawFrame)
    assert len(frame.audio) == 640
    assert serializer._media_frames == 1
    assert serializer._decoded_pcm_bytes == 640
    assert serializer._rejected_frames == 0


@pytest.mark.asyncio
async def test_pcmu_20ms_inbound_matches_pstn_codec_and_decodes_for_shared_pipeline():
    serializer = VobizFrameSerializer(call_id="call-test", stream_id="stream-test",
                                      encoding="audio/x-mulaw", sample_rate=8000)
    # 20 ms of non-silent G.711 mu-law caller audio at the observed PCMU rate.
    payload = bytes([0x00, 0x10, 0x20, 0x30, 0x90, 0xA0, 0xB0, 0xC0] * 20)
    frames = []
    for chunk in range(1, 21):
        event = {"event":"media", "streamId":"stream-test", "media":{
            "track":"inbound", "chunk":chunk, "payload":base64.b64encode(payload).decode()}}
        frame = await serializer.deserialize(json.dumps(event))
        if frame is not None:
            frames.append(frame)
    assert frames
    frame = frames[-1]
    assert frame.sample_rate == 16000 and frame.num_channels == 1
    assert all(len(item.audio) % 2 == 0 for item in frames)
    assert any(any(item.audio) for item in frames)
    assert serializer._last_payload_rms > 0
    assert math.sqrt(sum(sample * sample for item in frames for sample in struct.unpack(
        "<" + "h" * (len(item.audio) // 2), item.audio)) / sum(len(item.audio) // 2 for item in frames)) > 0
    assert serializer._decoded_pcm_bytes == sum(len(item.audio) for item in frames)


@pytest.mark.asyncio
async def test_bad_vobiz_media_is_counted_and_dropped_without_ending_pipeline():
    serializer = VobizFrameSerializer(call_id="call-test", stream_id="stream-test")
    bad = json.dumps({"event": "media", "streamId": "stream-test",
                      "media": {"track": "inbound", "chunk": 1, "payload": "!bad!"}})
    assert await serializer.deserialize(bad) is None
    assert serializer._rejected_frames == 1
    good = json.dumps({"event": "media", "streamId": "stream-test",
        "media": {"track": "inbound", "chunk": 2,
                  "payload": base64.b64encode(struct.pack(">" + "h" * 320, *([1400] * 320))).decode()}})
    assert isinstance(await serializer.deserialize(good), InputAudioRawFrame)


@pytest.mark.asyncio
async def test_barge_in_clears_playback_without_stale_ack_clearing_new_audio():
    serializer = VobizFrameSerializer(call_id="c",stream_id="s")
    state = {}
    serializer.configure_audio_playback_state(state,call_id="c")
    audio = OutputAudioRawFrame(b"\0\0"*320,16000,1)
    await serializer.serialize(audio)
    assert state["playback_until"] > 0
    assert json.loads(await serializer.serialize(InterruptionFrame()))["event"] == "clearAudio"
    assert state["playback_until"] == 0
    await serializer.serialize(audio)
    deadline = state["playback_until"]
    await serializer.deserialize(json.dumps({"event":"clearedAudio","streamId":"s"}))
    assert state["playback_until"] == deadline


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["not json", "[]", json.dumps({"event":"media","streamId":"s","media":None}),
    json.dumps({"event":"media","streamId":"s","media":{"chunk":1,"payload":"*invalid*"}})])
async def test_invalid_media_fails_closed(payload):
    serializer = VobizFrameSerializer(call_id="c",stream_id="s")
    assert await serializer.deserialize(payload) is None
    assert serializer._rejected_frames == 1


@pytest.mark.asyncio
async def test_vobiz_dial_builds_independent_callbacks_and_never_calls_plivo(configured, monkeypatch):
    from app.providers.telephony.vobiz import VobizTelephonyProvider
    monkeypatch.delenv("ENV",raising=False)
    provider = VobizTelephonyProvider()
    provider._request = AsyncMock(return_value={"request_uuid":"provider-c"})
    result = await provider.dial(to_number="15555550123",from_number="",webhook_url="https://voice.example.test",metadata={"call_id":"local-c"})
    assert result.provider_call_id == "provider-c"
    body = provider._request.call_args.kwargs["json"]
    assert "/vobiz/answer/local-c" in body["answer_url"]
    assert "/vobiz/status/local-c" in body["hangup_url"]
    assert body["from"] == "15555550100"
    provider._request.assert_awaited_once()


@pytest.mark.asyncio
async def test_billing_failure_is_sanitized_and_not_retried(configured, monkeypatch):
    import httpx
    import app.providers.telephony.vobiz as module
    from app.providers.telephony.base import TelephonyProviderError
    monkeypatch.delenv("ENV",raising=False)
    response = httpx.Response(402,json={"private":"never expose this"})
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(module.httpx,"AsyncClient",lambda **kwargs:client)
    with pytest.raises(TelephonyProviderError,match="HTTP 402") as exc:
        await module.VobizTelephonyProvider()._request("POST","Call/")
    assert not exc.value.retryable and "private" not in str(exc.value)
    client.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_linked_lead_tool_is_safe(monkeypatch):
    from app.api.v1 import vobiz as routes
    db = MagicMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:None))
    @asynccontextmanager
    async def session():
        yield db
    monkeypatch.setattr(routes,"AsyncSessionLocal",session)
    monkeypatch.setattr(routes,"load_call",AsyncMock(return_value=SimpleNamespace(status="in_progress",lead_id=None,tenant_id=uuid.uuid4())))
    result = await routes.execute_tool(uuid.uuid4(),"book_meeting",{"start_iso":"2030-01-01T09:00:00Z"})
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_terminal_callbacks_do_not_revive_calls_or_release_other_owners(monkeypatch):
    from app.services import vobiz_call_service as service, call_service
    cleanup = AsyncMock()
    monkeypatch.setattr(call_service,"reconcile_terminal_call_state",cleanup)
    call = SimpleNamespace(status="completed")
    db = SimpleNamespace(commit=AsyncMock())
    await service.apply_status(db,call,"ringing")
    assert call.status == "completed"
    cleanup.assert_awaited_once_with(db,call)


@pytest.mark.parametrize("form,status", [({"Event":"StartApp"},"in_progress"),({"Event":"Ring"},"ringing"),
    ({"Event":"Hangup","CallStatus":"busy"},"busy"),({"Event":"Hangup"},"completed"),({"Event":"StopStream"},"unknown")])
def test_provider_lifecycle_mapping(form,status):
    from app.api.v1.vobiz import callback_status
    assert callback_status(form) == status


@pytest.mark.asyncio
@pytest.mark.parametrize("first_provider",["plivo","vobiz"])
async def test_cross_provider_concurrent_dispatch_has_one_shared_slot(monkeypatch,first_provider):
    from tests.test_outbound_pipeline_routing import _allow_fake_dispatch, _ReservationStore, _dispatch_scope, _AtomicRedis
    from app.services import call_service
    from app.core import redis as redis_module
    dial = _allow_fake_dispatch(monkeypatch)
    monkeypatch.setattr(call_service,"_outbound_pipeline_blocker",lambda *args:None)
    redis = _AtomicRedis()
    monkeypatch.setattr(redis_module,"get_redis",lambda:redis)
    store = _ReservationStore()
    other = "vobiz" if first_provider == "plivo" else "plivo"
    scopes = [_dispatch_scope(store,"direct",first_provider),_dispatch_scope(store,"campaign",other)]
    results = await asyncio.gather(*(scope[0]() for scope in scopes))
    assert sum(result is not None for result in results) == 1
    dial.assert_awaited_once()
    for kind,result,(_,db,state,job) in zip(("direct","campaign"),results,scopes):
        if result is None:
            assert state.attempt_count == 0
            if kind == "campaign":
                assert job.status == "pending"


def test_vobiz_access_logs_redact_tokens_without_changing_plivo():
    import logging
    from app.core.vobiz_logging import VobizURLFilter
    record = logging.LogRecord("uvicorn.access",20,"",0,"%s %s",("POST","/api/v1/vobiz/answer/c?token=private-token"),None)
    assert VobizURLFilter().filter(record)
    assert "private-token" not in record.getMessage()
    other = logging.LogRecord("uvicorn.access",20,"",0,"%s",("/api/v1/plivo/xml/c?sig=unchanged",),None)
    VobizURLFilter().filter(other)
    assert other.getMessage() == "/api/v1/plivo/xml/c?sig=unchanged"


@pytest.mark.asyncio
async def test_callback_rejects_mismatched_provider_call_before_state_change(monkeypatch):
    from app.api.v1 import vobiz as routes
    from fastapi import HTTPException
    call = SimpleNamespace(provider_call_id="provider-one")
    monkeypatch.setattr(routes,"load_call",AsyncMock(return_value=call))
    with pytest.raises(HTTPException) as exc:
        await routes.bound_call(object(),uuid.uuid4(),{"CallUUID":"provider-two"})
    assert exc.value.status_code == 409
    assert call.provider_call_id == "provider-one"


@pytest.mark.asyncio
async def test_vobiz_status_reconciliation_never_uses_plivo(monkeypatch):
    from app.services import call_service, vobiz_call_service
    reconcile = AsyncMock(return_value="active")
    monkeypatch.setattr(vobiz_call_service,"reconcile_vobiz_call",reconcile)
    call = SimpleNamespace(telephony_provider="vobiz")
    db = object()
    assert await call_service.reconcile_plivo_call_status(db,call) == "active"
    reconcile.assert_awaited_once_with(db,call,provider=None)
