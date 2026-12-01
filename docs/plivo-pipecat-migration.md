# Plivo + Pipecat outbound stream

## Scope and status

The supported outbound path is Plivo Voice API → authenticated FastAPI answer callback → Plivo bidirectional WebSocket → FastAPI/Pipecat → configured STT and LLM frame processors → Piper TTS → Plivo. The legacy Asterisk/SIP/ARI/RTP path and provider fallbacks have been removed. `PLIVO_STREAMING_ENABLED` remains opt-in and defaults to false. Hosted STT/LLM providers remain disabled unless explicitly configured; mock inference is for protocol tests only.

## Call flow

```text
Plivo Voice API outbound call
  → existing FastAPI answer URL (authenticated Plivo V3 + internal HMAC)
  → <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
  → signed WSS /api/v1/plivo/stream/{internal_call_id}
  → Pipecat FastAPI WebSocket transport + PlivoFrameSerializer
  → μ-law/8 kHz converted by Pipecat to mono PCM/16 kHz
  → mock STT → mock LLM (validation only)
  → custom Pipecat Piper adapter (preloaded Hindi Priyamvada or English Kristin) → PCM/16 kHz frames
  → PlivoFrameSerializer converts output to μ-law/8 kHz playAudio
  → Plivo → caller
```

The WebSocket start event carries Plivo's provider call ID and stream ID. The internal call UUID in the signed path correlates to the existing `calls` row. Stop, disconnect, and pipeline cancellation close the Pipecat task. Speech onset sends Pipecat `InterruptionFrame`, which cancels TTS and serializes to Plivo `clearAudio`.

## Configuration

- `PLIVO_STREAMING_ENABLED=false` makes the answer callback fail closed; there is no SIP fallback.
- `BACKEND_URL` must be the public HTTPS origin before streaming can be enabled; the route derives the WSS URL from it and fails closed for HTTP origins.
- `PLIVO_STREAM_STT_MODE=adapter` and `PLIVO_STREAM_LLM_MODE=adapter` require importable `module:factory` paths that return Pipecat `FrameProcessor`s. Mock processors are protocol-test-only and rejected for live calls.
- `PLIVO_STREAM_USE_HOSTED_STT=false` and `PLIVO_STREAM_USE_HOSTED_LLM=false` are fail-closed switches. No hosted provider is wired, and setting either true causes startup refusal.
- Existing `PLIVO_AUTH_TOKEN` and `JWT_SECRET` are used only for signature verification/internal callback HMAC. Never put values in logs or example files.
- `TTS_PROVIDER_NAME=piper` selects the custom adapter over both process-preloaded Piper voices. `PIPER_VOICE_DIR` contains `.onnx` and `.onnx.json` files for `PIPER_HINDI_VOICE` and `PIPER_ENGLISH_VOICE`; Docker bundles these under `/opt/piper/voices`.

## Models, dependencies, and audio

Pipecat is pinned to 1.15.0 with the WebSocket and Piper extras; `piper-tts` is pinned to 1.8.0. Piper's two ONNX voice files are downloaded during image build. The custom Pipecat TTS adapter chooses a voice per response, converts model PCM to mono PCM16 at 16 kHz, and the Plivo serializer converts to/from μ-law at 8 kHz. No local LLM runtime or hosted inference dependency is added here. The Hindi Priyamvada model card states CC BY-NC-SA 4.0; commercial deployment requires resolving that voice-data license.

## Local validation and startup

From `apps/api`, install the project's root and voice requirements into the selected environment, then run the focused, offline stream tests:

```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-voice.txt
python -m pytest --noconftest -p no:cacheprovider -q tests/test_plivo_stream.py
```

The API health endpoints remain `/health` and `/ready`. Do not enable streaming until a public HTTPS/WSS origin and signature canonicalization have been verified through the actual reverse-proxy path. No services are started by these unit tests.

## Troubleshooting and limits

- An HTTP callback with streaming disabled returns a service-unavailable error; no alternate provider or legacy XML is used.
- Streaming requires `BACKEND_URL` to use HTTPS; otherwise the answer callback fails closed.
- A missing/invalid Plivo V3 WebSocket signature or internal HMAC closes the socket before pipeline setup.
- The initial `start` event must describe μ-law/8 kHz audio. Media stream IDs are checked and Plivo's `stop` ends the Pipecat pipeline.
- A successful synthetic test does not verify public WebSocket reachability, account/subaccount signature token selection, Piper model asset availability at startup, actual transcription, language-model responses, latency, or a live call.

## Controlled live-call procedure (not authorized or performed here)

Before any live call, separately approve the inference arrangement, confirm public HTTPS/WSS callback routing and Plivo WebSocket signatures, replace mock STT/LLM with explicitly approved implementations, and run an approved one-call test. Do not make a paid call as part of offline validation.
