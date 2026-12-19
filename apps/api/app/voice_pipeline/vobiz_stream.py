"""Vobiz wire protocol: network-order inbound L16, little-endian playback."""
import base64
import binascii
import json
import math
import struct
import time
from array import array
import structlog
from pipecat.audio.utils import create_stream_resampler, ulaw_to_pcm
from pipecat.frames.frames import AudioRawFrame, InputAudioRawFrame, InterruptionFrame, EndFrame
from pipecat.serializers.base_serializer import FrameSerializer


class VobizFrameSerializer(FrameSerializer):
    def __init__(self, *, call_id: str, stream_id: str, encoding="audio/x-l16", sample_rate=16000):
        super().__init__()
        if (encoding, sample_rate) not in {("audio/x-l16",8000),("audio/x-l16",16000),("audio/x-mulaw",8000)}:
            raise ValueError("Unsupported Vobiz inbound format")
        self.call_id, self.stream_id = call_id, stream_id
        self.encoding, self.sample_rate = encoding, sample_rate
        self._input_resampler = create_stream_resampler()
        self._output_resampler = create_stream_resampler()
        self._state = {}
        self._last_chunk = -1
        self._audio_generation = 0
        self._cleared_generation = -1
        self._last_audio_turn = None
        # Call-scoped, payload-free receive diagnostics. Emit first frame and
        # then at most once per second (normally every ~50 20 ms packets).
        self._media_frames = 0
        self._decoded_pcm_bytes = 0
        self._rejected_frames = 0
        self._last_receive_log_at = 0.0

    def _log_receive(self, *, frame_bytes=0, rms=0.0, rejected=False, reason=None):
        now = time.monotonic()
        if self._media_frames != 1 and now - self._last_receive_log_at < 1.0:
            return
        structlog.get_logger(__name__).info(
            "vobiz_inbound_audio_diagnostic", call_id=self.call_id,
            media_frames=self._media_frames, decoded_pcm_bytes=self._decoded_pcm_bytes,
            rejected_frames=self._rejected_frames, frame_bytes=frame_bytes,
            payload_decoded_rms=round(getattr(self, "_last_payload_rms", 0.0), 1),
            pcm16_rms=round(rms, 1), sample_rate=16000,
            reason=reason,
        )
        self._last_receive_log_at = now

    def configure_audio_playback_state(self, state, *, call_id):
        self._state = state
        state["wire_tracking"] = True

    async def deserialize(self, value):
        try:
            event = json.loads(value)
            if not isinstance(event, dict):
                raise ValueError("event_not_object")
            if event.get("event") == "clearedAudio":
                if event.get("streamId") == self.stream_id and self._audio_generation == self._cleared_generation:
                    self._state["playback_until"] = 0.0
                return None
            if event.get("event") != "media":
                return None
            if event.get("streamId") != self.stream_id:
                return None
            self._media_frames += 1
            media = event["media"]
            if not isinstance(media, dict):
                raise ValueError("media_not_object")
            if media.get("track", "inbound") != "inbound":
                return None
            chunk = int(media["chunk"])
            if chunk <= self._last_chunk:
                return None
            data = base64.b64decode(media["payload"], validate=True)
            if len(data) > 32000:
                raise ValueError()
            if self.encoding == "audio/x-l16":
                if len(data) % 2:
                    raise ValueError()
                wire_samples = struct.unpack(f">{len(data) // 2}h", data) if data else ()
                self._last_payload_rms = math.sqrt(sum(x*x for x in wire_samples) / len(wire_samples)) if wire_samples else 0.0
                samples = array("h")
                samples.frombytes(data)
                samples.byteswap()
                data = samples.tobytes()
                if self.sample_rate != 16000:
                    data = await self._input_resampler.resample(data, self.sample_rate,16000)
            else:
                # μ-law -> linear PCM16 energy estimate on the original 8 kHz
                # payload, before Pipecat's streaming upsampler.
                def decode_ulaw(sample):
                    value = (~sample) & 0xFF
                    magnitude = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
                    return (0x84 - magnitude) if value & 0x80 else (magnitude - 0x84)
                wire_samples = [decode_ulaw(sample) for sample in data]
                self._last_payload_rms = math.sqrt(sum(x*x for x in wire_samples) / len(wire_samples)) if wire_samples else 0.0
                data = await ulaw_to_pcm(data,8000,16000,self._input_resampler)
            self._last_chunk = chunk
            self._decoded_pcm_bytes += len(data)
            samples = struct.unpack(f"<{len(data) // 2}h", data) if data else ()
            rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) if samples else 0.0
            self._log_receive(frame_bytes=len(data), rms=rms)
            return InputAudioRawFrame(data,16000,1) if data else None
        except (ValueError, TypeError, KeyError, binascii.Error, OverflowError) as exc:
            # A malformed/unsupported packet must not terminate the shared
            # pipeline; drop that packet and expose only a safe reason class.
            self._rejected_frames += 1
            self._log_receive(rejected=True, reason=type(exc).__name__)
            return None

    async def serialize(self, frame):
        if isinstance(frame,InterruptionFrame):
            self._state["playback_until"] = 0.0
            self._cleared_generation = self._audio_generation
            return json.dumps({"event":"clearAudio","streamId":self.stream_id})
        if isinstance(frame, AudioRawFrame):
            if frame.num_channels != 1 or len(frame.audio) % 2:
                raise ValueError("Vobiz playback requires aligned mono PCM16")
            data = frame.audio
            if frame.sample_rate != 16000:
                data = await self._output_resampler.resample(data,frame.sample_rate,16000)
            if not data:
                return None
            self._audio_generation += 1
            self._state["playback_until"] = max(time.monotonic(),self._state.get("playback_until",0)) + len(data)/32000
            turn = self._state.get("turn_id",0)
            if turn != self._last_audio_turn:
                self._last_audio_turn = turn
                structlog.get_logger(__name__).info("vobiz_turn_first_outbound_audio_frame", call_id=self.call_id,
                    turn_id=turn, monotonic_ns=time.monotonic_ns(), sample_rate=16000)
            return json.dumps({"event":"playAudio","streamId":self.stream_id,"media":{
                "contentType":"audio/x-l16","sampleRate":16000,"payload":base64.b64encode(data).decode(),
            }})
        return None


def validate_vobiz_start(event, provider_call_id, *, local_call_id=None):
    if not isinstance(event,dict) or event.get("event") != "start":
        raise ValueError("Expected Vobiz start")
    start = event.get("start",{})
    if not isinstance(start, dict):
        raise ValueError("Malformed Vobiz start")
    if start.get("callId") != provider_call_id or not isinstance(start.get("streamId"),str) or not start["streamId"]:
        raise ValueError("Vobiz call/stream mismatch")
    media = start.get("mediaFormat",{})
    if not isinstance(media, dict):
        raise ValueError("Malformed Vobiz media format")
    return VobizFrameSerializer(call_id=str(local_call_id or provider_call_id),stream_id=start["streamId"],encoding=media.get("encoding"),sample_rate=int(media.get("sampleRate",0)))
