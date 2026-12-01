# Local Plivo + Pipecat deployment checklist

## Supported call path

Plivo Voice API outbound call -> signed FastAPI answer callback -> Plivo bidirectional WSS stream -> FastAPI/Pipecat -> mock STT -> mock LLM -> Piper TTS (Hindi Priyamvada / English Kristin) -> Plivo.

Asterisk, ARI, SIP dialing, custom RTP, Exotel and mock telephony adapters are removed. The Celery worker still dispatches due calls and performs unrelated application jobs; it is not an ARI voice worker.

## Before enabling stream calls

- Set `TELEPHONY_PROVIDER_MODE=plivo`.
- Set `PLIVO_STREAMING_ENABLED=true` only after public HTTPS and WSS forwarding have been independently verified.
- Keep `PLIVO_STREAM_STT_MODE=mock` and `PLIVO_STREAM_LLM_MODE=mock` until an inference arrangement is explicitly approved.
- Keep hosted STT and hosted LLM flags false.
- Keep `TTS_PROVIDER_NAME=piper`; both Piper ONNX voice files and JSON configs are bundled under `/opt/piper/voices` in the backend image.
- Review the Hindi voice dataset license before commercial use; the Priyamvada model card specifies CC BY-NC-SA 4.0.
- Set `BACKEND_URL` to the stable public HTTPS origin; callback URLs use HTTPS and streaming converts the same authority to WSS.
- Configure the backend's optional `TAILSCALE_BACKEND_BIND_ADDRESS` only when the existing gateway requires a host-interface binding. It is unrelated to media/RTP.
- Ensure PostgreSQL and Redis are configured and healthy. Redis is used for replay protection and per-call stream ownership.
- Confirm the correct Plivo account/subaccount credentials are already provisioned. Do not copy one token into the main-account token setting.

## Safe local validation

From the repository root:

```powershell
docker compose config --quiet
docker compose up -d postgres redis
docker compose up -d --no-deps backend worker scheduler frontend
```

The second command does not run the `migrate` service. Backend/worker startup may still require an already-current database schema. Do not run migrations without reviewing and approving them separately.

Check `http://127.0.0.1:8001/health`, `http://127.0.0.1:8001/ready`, and `http://localhost:3000`. Unit tests use mocked STT/LLM and synthetic signatures; they do not prove public Plivo connectivity, real inference, or two-way caller audio.

## Explicitly not done by this checklist

No real call, provider API call, account change, Oracle/OpenResty change, firewall change, migration, or service restart is authorized by this document.
