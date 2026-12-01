# AI-Final-Voice-Agent — Read-Only Repository Audit

Audit date: 2026-11-16. Scope: current working tree and local non-secret configuration status. No Docker command, database access, migration, external provider request, service start, or call was performed. The only created file is this report.

## Executive summary

- **Readiness: 2/10 — local protocol demo only; not production ready.** The source has a coherent Plivo/Pipecat/Kokoro path and focused tests pass, but the current local telephony mode blocks outbound calls and the STT/LLM stages are deliberately non-functional mocks.
- The `/calls/dial` direct path bypasses the existing eligibility engine, so DNC/consent/calling-hour controls are not applied there.
- Current `.venv312` has redis-py 5.0.8 although source now pins 6.1.0; the Docker image was not inspected or rebuilt.
- Production runtime, database migration revision, public HTTPS/WSS, provider signature/token scope, and actual audio delivery are **UNVERIFIED**.
- Redis is both Celery broker/cache and stream-security state, but Compose configures neither authentication nor persistence.
- Tests run: 75 passed (mocked/offline, with `--noconftest`); no live or service-level behavior is established.
- Git has extensive existing user changes (71 tracked paths changed and 7 untracked paths before this report); none were altered by this audit.

## Architecture and call-flow diagram

```text
Frontend (Next.js, port 3000)
  -> FastAPI (port 8001, apps/api/app/main.py)
       -> PostgreSQL / SQLAlchemy / Alembic
       -> Redis (rate limits, Plivo stream nonce/mapping/lease, Celery broker/results)
       -> POST /api/v1/calls/dial (direct) -> call_service -> Plivo Voice API
       -> POST /api/v1/leads/{lead_id}/call -> eligibility/CallJob -> Celery dial_call -> call_service -> Plivo
             -> Plivo answer callback /api/v1/plivo/xml/{call_id}
             -> signed bidirectional Stream XML (WSS)
             -> /api/v1/plivo/stream/{call_id}
             -> Pipecat Plivo serializer + FastAPI WebSocket transport
             -> mock audio-turn detector (not speech recognition)
             -> mock response processor (fixed protocol response)
             -> existing Kokoro TTS -> Plivo playAudio
       -> Plivo status callback -> call finalization

Celery worker: CRM/import/scheduled-call/background tasks; scheduler: Celery beat.
Post-call transcript/analysis is wired to the local browser voice-test route, not the Plivo stream callback.
No Asterisk/ARI/RTP Compose service is present in the current working tree.
```

## Findings

| ID | Severity | Area | Evidence | Impact | Recommended fix |
|---|---|---|---|---|---|
| F-01 | Critical | Outbound eligibility/compliance | [`call_service.py`](./apps/api/app/services/call_service.py#L156) creates/finds a Lead and dials at lines 198–219 without `evaluate_eligibility`; the scheduled path does call it at lines 96–103. DNC and consent fields exist in [`engine.py`](./apps/api/app/eligibility/engine.py#L38) and [`lead.py`](./apps/api/app/models/lead.py#L61). | A manager-authenticated direct call can bypass DNC, consent-required, attempt, active-job and calling-hours checks. | Route all outbound entrypoints through one atomic eligibility/idempotency service before any provider request. Require evidence-backed consent and DNC screening. |
| F-02 | High | Local call configuration | The `.env` key-state check found `TELEPHONY_PROVIDER_MODE` does not equal `plivo`; `_outbound_pipeline_blocker` rejects that at [`call_service.py`](./apps/api/app/services/call_service.py#L33). No `.env` value is reproduced here. | Current local outbound API path fails closed before dialing. | Correct the non-secret local mode only after reviewing the environment; do not alter credentials. |
| F-03 | Critical | Conversational capability | [`plivo_stream.py`](./apps/api/app/voice_pipeline/plivo_stream.py#L122) emits a transcription describing PCM byte count rather than recognizing speech (lines 144–155); `MockLLMProcessor` is the fixed response stage at lines 200–218. | A call may stream audio but cannot understand caller speech or provide real conversational responses. | Approve and configure an inference plan before claiming an AI-agent experience. |
| F-04 | High | API-key RBAC | The API-key helper documents a limited integration role at [`tenant.py`](./apps/api/app/security/tenant.py#L35) but returns `UserRole.ADMIN` at lines 51–52; `require_manager` accepts manager-or-higher in [`rbac.py`](./apps/api/app/security/rbac.py#L15). | API keys can authorize manager/admin actions, including outbound calls, contrary to the helper’s stated scope. | Use a non-hierarchical integration permission set and test every API-key route. |
| F-05 | High | Public voice-test endpoint | [`voice_test.py`](./apps/api/app/api/v1/voice_test.py#L29) accepts unauthenticated WebSockets; it accepts at line 38, may select/create a tenant and create a call row at lines 48–79, then starts a voice session at lines 100–115. | Public resource consumption, tenant/call-record creation, and possible use of configured providers; HTTP rate-limit middleware does not cover WebSockets. | Disable outside development or require authenticated tenant-scoped access and connection limits. |
| F-06 | High | Logging/secrets/PII | [`errors.py`](./apps/api/app/core/errors.py#L53) logs `str(request.url)` at line 55, which includes callback query strings; [`call_service.py`](./apps/api/app/services/call_service.py#L239) stores destination number in event JSON and line 247 adds it to audit metadata. | Signed callback query values and phone numbers can enter logs/audit payloads; retention/access controls are not demonstrated. | Log only path without query; redact/minimize phone data; define access and retention policy. |
| F-07 | High | Celery delivery/idempotency | [`tasks.py`](./apps/api/app/workers/tasks.py#L101) sets `max_retries=3`; task claims and commits `locked` before provider work at lines 108–114. No retry path or lock lease/reaper exists in this task. | A worker crash/provider exception can leave a job locked; late-ack redelivery then sees non-pending status and returns, risking a lost call. `max_retries` alone does not retry. | Add lease/attempt state recovery and explicit bounded retry semantics with provider idempotency. |
| F-08 | High | Migration/startup safety | [`docker-compose.yml`](./docker-compose.yml#L1) says migrations run automatically; API anchor depends on `migrate` succeeding at lines 5–9, and `migrate` runs `alembic upgrade head` at lines 20–25. | Ordinary Compose startup can modify the database schema without an explicit operator migration step. | Separate migration execution from normal app startup and require an approved migration procedure. |
| F-09 | High | Redis durability/security | [`docker-compose.yml`](./docker-compose.yml#L17) uses Redis without auth configuration or a data volume; only PostgreSQL receives a named volume at lines 12–19/60. | Redis restart loses queue/result/security lease state; unauthenticated Redis is unsafe if exposed or shared outside the isolated dev network. | Production Redis must be private, authenticated, monitored and configured for an explicit persistence/recovery policy. |
| F-10 | High | Dependency reproducibility | [`requirements.txt`](./apps/api/requirements.txt#L11) now pins redis 6.1.0 and Celery 5.4.0 at line 12, but no Kombu pin is present; [`requirements-voice.txt`](./apps/api/requirements-voice.txt#L2) pins Pipecat only, while most remaining voice deps are lower-bounded. | A clean resolution can drift; local test interpreter remains Redis 5.0.8, Kombu 5.7.0, Celery 5.4.0. The image build was not verified. | Keep Redis >=6.1 for the reported Kombu transport guard; generate/verify a fully resolved lock and test the actual image build. |
| F-11 | High | Post-call processing | [`plivo.py`](./apps/api/app/api/v1/plivo.py#L608) finalizes status at lines 652–662; source reference search finds `execute_post_call_pipeline` called by [`voice_test.py`](./apps/api/app/api/v1/voice_test.py#L205) only. | Plivo stream calls do not currently persist transcript segments, summary, lead classification, or CRM post-call results through this callback path. | Add an idempotent post-call task after the stream produces real transcripts, with bounded retries and privacy controls. |
| F-12 | High | Consent and India compliance | [`tenant.py`](./apps/api/app/models/tenant.py#L29) defines default calling hours, but `consent_required` defaults false at line 50; [`lead.py`](./apps/api/app/models/lead.py#L61) stores DNC booleans/eligibility, not consent source, timestamp, scope or proof. | The code does not establish auditable consent, TRAI/DND screening, calling-hour compliance or complaint handling for real outbound calls. | Obtain legal/compliance review and implement consent evidence, national DNC/permission checks, and auditable opt-out enforcement. Current legal requirements are not externally verified in this audit. |
| F-13 | Medium | Rate limiting | [`rate_limit.py`](./apps/api/app/security/rate_limit.py#L21) uses Redis fixed windows; lines 36–37 fail open on Redis exceptions. | Auth/API throttling is bypassed during Redis failure. | Fail closed for security-sensitive operations or use a separately reliable limiter; add alerting. |
| F-14 | Medium | Docker health/network | [`docker-compose.yml`](./docker-compose.yml#L31) publishes backend to loopback and a required Tailscale address; line 34 healthcheck probes only `/health`, not `/ready`; frontend/observability port mappings at lines 48–58 bind without loopback restrictions. | Compose may mark backend healthy despite DB/Redis readiness failure; frontend/optional dashboards may bind on every host interface. | Use readiness healthchecks and bind dev-only dashboards/frontend deliberately; verify host firewall/network policy. |
| F-15 | Medium | Config drift | `.env` contains Kokoro model/voice keys not listed in `.env.example`; conversely example defines language-specific speed keys not present in current settings. [`config.py`](./apps/api/app/core/config.py#L93) defines model/voice/default-language/single-speed keys; `.env.example` entries are around lines 57–59. | New setup may silently use defaults or ignore documented settings. | Keep example keys synchronized with `Settings`; validate required values at startup. |
| F-16 | Medium | Build size/time | [`Dockerfile`](./apps/api/Dockerfile#L13) installs base requirements, then CPU Torch and all voice dependencies at lines 15–17; voice requirements include Faster-Whisper, ONNX Runtime, SciPy, sentence-transformers and Kokoro. | Large native/model-adjacent dependency downloads/resolution can make builds slow and images large. Exact cause of the prior stall is **UNVERIFIED** because no build was run/read here. | Use a lock, build cache, dependency layering and a reviewed runtime-only dependency split; do not infer the old stall cause. |

## 1. Project overview and repository map

- Product: VoxAI multi-tenant calling/CRM/knowledge workspace. Main stack: Next.js frontend, FastAPI, PostgreSQL/pgvector, Redis, SQLAlchemy/Alembic, Celery/Beat, Plivo Voice API, Pipecat, Kokoro. Evidence: [`README.md`](./README.md#L1)–[`README.md`](./README.md#L9), [`docker-compose.yml`](./docker-compose.yml#L11), [`plivo.py`](./apps/api/app/api/v1/plivo.py#L385).
- `apps/api/app/api/v1/`: HTTP/WebSocket routes; `services/`: business logic; `providers/`: telephony, voice, CRM, calendar; `voice_pipeline/`: Plivo Pipecat stream plus older local browser voice-test pipeline; `models/`, `schemas/`, `workers/`, `alembic/versions/`: data, contracts, background jobs, schema history. Evidence: [`api/v1/__init__.py`](./apps/api/app/api/v1/__init__.py#L1), [`README.md`](./README.md#L1).
- Docker services in the source Compose file: `postgres`, `redis`, `migrate`, `backend`, `worker`, `scheduler`, `frontend`; `prometheus` and `grafana` are optional. There is no separate `voice-worker` or Asterisk service in this Compose file. Evidence: [`docker-compose.yml`](./docker-compose.yml#L11)–[`docker-compose.yml`](./docker-compose.yml#L58).
- The current Git working tree contains broad pre-existing migration changes including deletion of Asterisk/ARI/RTP and old provider/test files. This report did not create or alter those changes. Evidence: initial `git status --short --branch` and `git diff --stat` captured during this audit.

## 2. Architecture and call flow

- Direct outbound route: `POST /api/v1/calls/dial` (manager role) -> `initiate_outbound_call()` -> Plivo REST Voice API; it sends answer and status callback URLs from [`plivo.py`](./apps/api/app/providers/telephony/plivo.py#L29) and calls from [`call_service.py`](./apps/api/app/services/call_service.py#L156). Plivo callback returns bidirectional `<Stream>` XML and maps its CallUUID to the stored call; see [`plivo.py`](./apps/api/app/api/v1/plivo.py#L302) and lines 266–280.
- Scheduled path: `POST /api/v1/leads/{lead_id}/call` -> `CallJob`/eligibility -> Celery `dial_call` -> `dispatch_call_job` -> Plivo. The scheduled service invokes `evaluate_eligibility`; the direct API service does not. Evidence: [`leads.py`](./apps/api/app/api/v1/leads.py#L89), [`tasks.py`](./apps/api/app/workers/tasks.py#L101), [`call_service.py`](./apps/api/app/services/call_service.py#L88).
- Media: Plivo WSS -> signature + nonce validation -> call/provider/stream identity checks -> Redis claim -> Pipecat FastAPI WebSocket transport/Plivo serializer -> mock STT -> mock LLM -> existing Kokoro -> serializer -> Plivo. Evidence: [`plivo.py`](./apps/api/app/api/v1/plivo.py#L385), [`plivo_stream.py`](./apps/api/app/voice_pipeline/plivo_stream.py#L281).
- `parse_inbound_webhook()` exists in the Plivo adapter, but no inbound-call route/answer flow was found in the registered routes. Current supported telephony path is outbound only; inbound processing is **UNVERIFIED/not located**. Evidence: [`plivo.py`](./apps/api/app/providers/telephony/plivo.py#L126), route registration in [`api/v1/__init__.py`](./apps/api/app/api/v1/__init__.py#L7).
- `execute_post_call_pipeline()` persists transcripts and runs analysis/lead updates/CRM sync, but the only call site found is the browser voice-test route. Plivo status callback finalizes status without invoking that pipeline. Evidence: [`call_service.py`](./apps/api/app/services/call_service.py#L356), [`voice_test.py`](./apps/api/app/api/v1/voice_test.py#L205), [`plivo.py`](./apps/api/app/api/v1/plivo.py#L652).

## 3. Backend API, contracts and authentication

`main.py` registers the API router under `/api/v1` and a root realtime router; `/health`, `/ready`, `/metrics` are operational endpoints. Evidence: [`main.py`](./apps/api/app/main.py#L83)–[`main.py`](./apps/api/app/main.py#L113).

Route inventory (route decorators in the linked files; API prefix `/api/v1`):

- Auth: `POST /auth/signup`, `/login`, `/password-reset/request`, `/password-reset/confirm`, `/refresh`, `/logout`; `GET /auth/me`. Public credential endpoints are rate-limited; `/me` requires an active user. Evidence: [`auth.py`](./apps/api/app/api/v1/auth.py#L54), [`auth.py`](./apps/api/app/api/v1/auth.py#L162), [`auth.py`](./apps/api/app/api/v1/auth.py#L192).
- Calls: `POST /calls/dial`; `GET /calls`; `GET /calls/{call_id}`. Dial requires manager; read requires any authenticated role. `OutboundDialRequest` is the Pydantic request and `CallOut` response. Evidence: [`calls.py`](./apps/api/app/api/v1/calls.py#L19), [`calls.py`](./apps/api/app/api/v1/calls.py#L37), [`schemas/call.py`](./apps/api/app/schemas/call.py#L8).
- Leads: `GET /leads`, `GET /leads/{id}`, `GET /leads/{id}/eligibility`, `POST /leads/{id}/call`, `POST /leads/{id}/do-not-call`; reads use any role, queue/DNC use manager. Evidence: [`leads.py`](./apps/api/app/api/v1/leads.py#L24), [`leads.py`](./apps/api/app/api/v1/leads.py#L89).
- CRM: `GET /crm/connections`, `POST /crm/connect`, `PUT /crm/{provider}/config`, `GET /crm/google_sheets/sheets`, `GET /crm/google_sheets/headers`, `GET /crm/oauth/{provider}/callback`, `POST /crm/{provider}/sync`, `GET /crm/sync-history`, `DELETE /crm/{provider}`. Most management operations require admin; OAuth callback relies on signed state. Evidence: [`crm.py`](./apps/api/app/api/v1/crm.py#L25), [`crm.py`](./apps/api/app/api/v1/crm.py#L132), [`crm.py`](./apps/api/app/api/v1/crm.py#L155).
- Knowledge: `GET /knowledge`, `POST /knowledge/upload`, `/text`, `/website`, `/{doc_id}/reprocess`, `DELETE /{doc_id}`, `GET /search`; read requires any role and mutations admin. Evidence: [`knowledge.py`](./apps/api/app/api/v1/knowledge.py#L43), [`knowledge.py`](./apps/api/app/api/v1/knowledge.py#L50).
- Imports: `POST /leads-import/excel/preview`, `/{job_id}/sheet`, `/validate`, `/confirm`; `GET /jobs`, `GET /{job_id}`; all admin. Evidence: [`leads_import.py`](./apps/api/app/api/v1/leads_import.py#L66), [`leads_import.py`](./apps/api/app/api/v1/leads_import.py#L164).
- Meetings: `GET /meetings/availability`, `GET /meetings`, `POST /meetings`; reads any role, create manager. Evidence: [`meetings.py`](./apps/api/app/api/v1/meetings.py#L21), [`meetings.py`](./apps/api/app/api/v1/meetings.py#L41).
- Other authenticated routes: analytics overview; integration catalogue/Google OAuth; tenant/me, business rules, AI status; user list/create; API-key list/create/revoke; audit list. Evidence: [`analytics.py`](./apps/api/app/api/v1/analytics.py#L13), [`integrations.py`](./apps/api/app/api/v1/integrations.py#L22), [`tenants.py`](./apps/api/app/api/v1/tenants.py#L18), [`users.py`](./apps/api/app/api/v1/users.py#L26), [`api_keys.py`](./apps/api/app/api/v1/api_keys.py#L24), [`audit.py`](./apps/api/app/api/v1/audit.py#L33).
- Provider webhooks: CRM `POST /webhooks/crm/{provider}/{connection_id}` uses stored secret signature and a 1 MB body cap; timestamp replay window is enforced only when the timestamp header exists. Telephony `POST /webhooks/telephony/{provider}/{call_id}` uses internal HMAC and only checks provider ID if echoed. WhatsApp GET/POST verification/status routes are present; POST signature checking is conditional on non-mock mode. Evidence: [`webhooks.py`](./apps/api/app/api/v1/webhooks.py#L32), [`webhooks.py`](./apps/api/app/api/v1/webhooks.py#L48), [`webhooks.py`](./apps/api/app/api/v1/webhooks.py#L71), [`webhooks.py`](./apps/api/app/api/v1/webhooks.py#L110).
- Plivo: `GET|POST /plivo/xml/{call_id}`, `WS /plivo/stream/{call_id}`, `POST /plivo/status/{call_id}` validate provider signatures; WebSocket additionally validates internal HMAC, V3 nonce/replay, call/provider mapping, active state and a Redis lease. Evidence: [`plivo.py`](./apps/api/app/api/v1/plivo.py#L157), [`plivo.py`](./apps/api/app/api/v1/plivo.py#L302), [`plivo.py`](./apps/api/app/api/v1/plivo.py#L385), [`signing.py`](./apps/api/app/core/signing.py#L131).
- Realtime dashboard `WS /ws/events` requires an access JWT in query parameter and derives tenant from verified token. Evidence: [`ws.py`](./apps/api/app/api/v1/ws.py#L13).
- Local voice test: `WS /voice/ws/test`, `WS /voice/ws/test/{tenant_id}`, `GET /voice/test-page`; no auth dependency is present on the WebSocket handler. Evidence: [`voice_test.py`](./apps/api/app/api/v1/voice_test.py#L29), [`voice_test.py`](./apps/api/app/api/v1/voice_test.py#L222).

## 4. Celery and scheduler

- Celery uses Redis broker/results; task late acknowledgements and worker-loss requeue are enabled, prefetch is 1. Beat schedules CRM reconciliation every 300s, due call jobs every 15s and callbacks every 60s. Evidence: [`celery_app.py`](./apps/api/app/workers/celery_app.py#L5).
- CRM events, CRM sync and large imports use bounded autoretry with backoff. `dial_call` declares `max_retries=3` but does not call `self.retry()` and has no `autoretry_for`; the committed `locked` status is not leased/reaped. Evidence: [`tasks.py`](./apps/api/app/workers/tasks.py#L32), [`tasks.py`](./apps/api/app/workers/tasks.py#L101).
- The due-call dispatcher reads pending rows then queues tasks without atomically marking them dispatched; final row lock in `dial_call` prevents simultaneous provider dials in normal flow, but stale `locked` jobs need recovery. Callback scheduler similarly reads due rows and mutates after enqueue; concurrent Beat replicas could race. Evidence: [`tasks.py`](./apps/api/app/workers/tasks.py#L88), [`tasks.py`](./apps/api/app/workers/tasks.py#L129).
- No global hard/soft task time limit was found in Celery configuration. External CRM/provider clients have local HTTP timeouts, but imports/analysis do not have task-level ceilings. Long-running/hung task behavior remains a reliability risk.
- Scheduled job uniqueness uses tenant/idempotency key in [`scheduling.py`](./apps/api/app/models/scheduling.py#L12); direct `/calls/dial` has no request idempotency key or unique call constraint, so client retry can create a second outbound call.

## 5. Data layer and migrations

- SQLAlchemy models cover tenants/users/API keys, leads/call state, calls/events/transcripts/segments/recording metadata/analysis, CRM connections/events/jobs, import jobs, knowledge, integrations and scheduling/meetings/WhatsApp. Model directory: [`models/`](./apps/api/app/models/).
- Calls store provider IDs, from/to numbers, timestamps/status/end reason; `CallEvent.payload_json` can contain dialed numbers; transcripts/segments/analysis are `TEXT` fields. Evidence: [`call.py`](./apps/api/app/models/call.py#L19), [`call.py`](./apps/api/app/models/call.py#L36), [`call.py`](./apps/api/app/models/call.py#L42), [`call.py`](./apps/api/app/models/call.py#L48), [`call.py`](./apps/api/app/models/call.py#L76).
- Recordings model stores storage key and expiry timestamp, but source search found no retention-deletion task. Business rules default recording enabled. Evidence: [`call.py`](./apps/api/app/models/call.py#L67), [`tenant.py`](./apps/api/app/models/tenant.py#L39).
- Source migration chain is 0001→0002→0003→0004→0005→0006→0007. 0007 follows 0006 and alters `calls.end_reason` from String(64) to Text; model is Text. Evidence: [`0007_call_end_reason_text.py`](./apps/api/alembic/versions/0007_call_end_reason_text.py#L9), [`0007_call_end_reason_text.py`](./apps/api/alembic/versions/0007_call_end_reason_text.py#L15), [`call.py`](./apps/api/app/models/call.py#L36).
- **Database current revision and live schema are UNVERIFIED.** No database connection or migration was attempted.

## 6. Configuration and secrets

- `.env` exists and is ignored; `.env`, `.env.backup` and `apps/web/.env.local` are not tracked. A heuristic secret-pattern scan over the latest 30 commits produced zero matches; this is not a guarantee or formal secret scanner. Do not expose values. `.env.example` contains placeholders; see [`config.py`](./apps/api/app/core/config.py#L33) and `.env.example` lines 14–20.
- Status-only `.env` review: provider mode **INVALID** (not `plivo`); streaming flag **SET**; mock STT/LLM **SET**; hosted STT/LLM **disabled**; Kokoro selected; HTTPS-shaped backend origin **SET**; Plivo account ID/token/caller ID **SET**; main-account token override **MISSING**; Redis/Celery/JWT/encryption keys **SET**; required Tailscale bind key **SET**. Values, hosts and credentials are intentionally omitted. Provider credential scope/validity and public origin reachability are **UNVERIFIED**.
- Five non-secret Kokoro keys exist in `.env` but are absent from `.env.example`; the example instead includes two per-language speed keys not declared in settings. This is configuration documentation drift.
- Settings defaults are development/mock and include placeholder JWT/encryption values; production startup has explicit guards and seed/mock checks. Evidence: [`config.py`](./apps/api/app/core/config.py#L33), [`main.py`](./apps/api/app/main.py#L23).
- Compose embeds a database password literal in the Postgres service declaration. Its value is not repeated. Treat it as a local-development default only; production credentials must be secret-managed. Evidence: [`docker-compose.yml`](./docker-compose.yml#L12).
- CRM OAuth access/refresh tokens are modeled as encrypted fields; CRM webhook secret is a separate string field. Evidence: [`crm.py`](./apps/api/app/models/crm.py#L18), [`crm.py`](./apps/api/app/models/crm.py#L31). Verify encryption-at-rest for webhook secret before production.

## 7. Dependencies and Redis/Celery/Kombu pin verdict

- `requirements.txt` pins FastAPI 0.115.6, Pydantic 2.10.6, Celery 5.4.0, Redis 6.1.0, httpx 0.27.2, cryptography 43.0.1 and Groq SDK 0.11.0. `requirements-voice.txt` pins Pipecat 1.15.0; Faster-Whisper, Silero, ONNX Runtime, soundfile, SciPy, pydub, sentence-transformers and Kokoro use lower bounds rather than exact locks. Evidence: [`requirements.txt`](./apps/api/requirements.txt#L1), [`requirements.txt`](./apps/api/requirements.txt#L11), [`requirements-voice.txt`](./apps/api/requirements-voice.txt#L2), [`requirements-voice.txt`](./apps/api/requirements-voice.txt#L3).
- Current `.venv312` actual versions: redis 5.0.8, Celery 5.4.0, Kombu 5.7.0, Pipecat 1.15.0, FastAPI 0.162.0, Starlette 1.10.0, Pydantic 2.14.2, httpx 0.27.2, cryptography 43.0.1. `pip check` says no declared broken requirements. It does not detect the Redis transport runtime minimum reported in the prior failure.
- **Redis pin verdict: `redis==6.1.0` is the correct minimal source fix for the reported Kombu 5.7.0 Redis transport requirement (>=6.1.0), and Celery/Kombu remain within the declared Celery dependency family.** It is not installed in the current virtual environment and was not verified in a built image. Kombu is transitive/unpinned; voice requirements can drift on rebuild. Use a fully resolved lock for repeatable builds.
- The test environment has FastAPI/Pydantic/Starlette versions newer than the repository pins, so the 75 test pass is not a clean Docker-dependency-resolution proof. Tests emitted 14 deprecation warnings (Pydantic v2 class Config, Python `audioop`, and Pipecat deprecated `AudioContextTTSService`).
- A vulnerability/CVE audit is **UNVERIFIED**; this read-only pass did not query vulnerability feeds or run a networked audit tool. Do not interpret `pip check` as a security scan.

## 8. Docker and Compose

- Backend, worker and scheduler inherit the same `./apps/api` build context/Dockerfile. Backend runs Uvicorn; worker runs Celery worker concurrency 4; scheduler runs Celery Beat. Evidence: [`docker-compose.yml`](./docker-compose.yml#L2), [`docker-compose.yml`](./docker-compose.yml#L26), [`docker-compose.yml`](./docker-compose.yml#L35), [`docker-compose.yml`](./docker-compose.yml#L38).
- Dockerfile installs base requirements, then CPU Torch/Torchaudio and voice requirements, copies app/alembic/tests, then switches to non-root `app` user. Evidence: [`Dockerfile`](./apps/api/Dockerfile#L13), [`Dockerfile`](./apps/api/Dockerfile#L15), [`Dockerfile`](./apps/api/Dockerfile#L19), [`Dockerfile`](./apps/api/Dockerfile#L23).
- Kokoro model assets are outside the image and mounted read-only into backend only; both configured files were present in the host `models/kokoro` directory. Worker/scheduler do not need Kokoro in this configuration. Evidence: [`docker-compose.yml`](./docker-compose.yml#L28), [`config.py`](./apps/api/app/core/config.py#L93).
- PostgreSQL has persistent `pgdata`; Redis has no declared volume. Backend Compose healthcheck probes `/health`, while `/ready` checks database/Redis. Worker/scheduler have no healthchecks. Evidence: [`docker-compose.yml`](./docker-compose.yml#L15), [`docker-compose.yml`](./docker-compose.yml#L19), [`docker-compose.yml`](./docker-compose.yml#L34), [`main.py`](./apps/api/app/main.py#L92).
- Backend is published on loopback plus an explicitly required Tailscale interface address. Frontend and optional Prometheus/Grafana ports are published without host-interface restriction. Redis/Postgres have no host port mappings in this file.
- Docker image/container state and Compose validity were not checked because Docker operations were prohibited. No claim is made that services are running or healthy.

## 9. Security

- Good controls: password hashing, short-lived access/rotating refresh tokens, role checks, tenant IDs derived from verified JWT, encrypted integration OAuth tokens, provider HMAC/signature checks, atomic Redis nonce consumption and per-call stream claim. Evidence: [`auth_service.py`](./apps/api/app/services/auth_service.py#L44), [`tenant.py`](./apps/api/app/security/tenant.py#L56), [`plivo_stream_security.py`](./apps/api/app/voice_pipeline/plivo_stream_security.py#L69), [`plivo.py`](./apps/api/app/api/v1/plivo.py#L397).
- High-priority gaps: API keys are elevated to admin (F-04); voice test WebSocket is unauthenticated (F-05); errors can log full URL query and signed values (F-06); direct dialing bypasses eligibility (F-01); rate limiting fails open if Redis fails (F-13).
- CORS uses configured origins with credentials, but allows all methods and headers. `/metrics` has no explicit auth; whether it is externally reachable depends on deployment ingress. Evidence: [`main.py`](./apps/api/app/main.py#L58), [`main.py`](./apps/api/app/main.py#L112).
- Tenant-provided URL validation rejects local/reserved addresses but explicitly states DNS rebinding needs network egress controls. Evidence: [`ssrf.py`](./apps/api/app/security/ssrf.py#L1), [`ssrf.py`](./apps/api/app/security/ssrf.py#L16).
- No request-level idempotency key exists for direct call creation; scheduled call jobs have a DB unique idempotency key. Evidence: [`calls.py`](./apps/api/app/api/v1/calls.py#L19), [`scheduling.py`](./apps/api/app/models/scheduling.py#L26).

## 10. Reliability and observability

- Structured logs, request IDs, `/health`, `/ready`, Prometheus metrics and Redis stream leases are present. Evidence: [`errors.py`](./apps/api/app/core/errors.py#L20), [`main.py`](./apps/api/app/main.py#L87), [`main.py`](./apps/api/app/main.py#L92), [`plivo_stream_security.py`](./apps/api/app/voice_pipeline/plivo_stream_security.py#L140).
- No alert routing/notification configuration was found in the inspected Compose/API source. Prometheus/Grafana are optional profile services; actual scrape targets/runtime availability are **UNVERIFIED**.
- Readiness depends on DB and Redis but Compose health uses liveness `/health`; worker and Beat lack healthchecks. Redis loss also affects broker, rate limits and stream security; stream security fails closed while rate limiting fails open.
- Celery task lease/retry hazards and callback race are described above. Graceful shutdown of Pipecat cleanup is implemented in the stream route’s `finally`, but runtime shutdown under worker/process termination is **UNVERIFIED**.

## 11. India outbound-call compliance

- Code has tenant calling timezone/hours/day defaults, attempt limits, DNC booleans and a configurable consent-required switch. Evidence: [`tenant.py`](./apps/api/app/models/tenant.py#L29), [`tenant.py`](./apps/api/app/models/tenant.py#L36), [`tenant.py`](./apps/api/app/models/tenant.py#L50), [`lead.py`](./apps/api/app/models/lead.py#L61).
- Direct call route does not invoke that rules engine; consent defaults off and there is no consent evidence schema in the inspected Lead/Call models. No TRAI/DND registry integration, consent-source audit, caller disclosure, recording notice, retention/deletion schedule, or complaint/opt-out escalation was found in this source pass.
- Current Indian telecom/legal obligations and applicability are **UNVERIFIED** because the audit was restricted to local repository sources and did not browse official legal sources. Obtain legal review before real outbound campaigns.

## 12. Tests and coverage

- Safe focused command run from `apps/api` with destructive `conftest.py` bypassed: `& 'C:\Users\Aman\OneDrive - VVNT\Documents\ChatGPT\AI-Final-Voice-Agent\.venv312\Scripts\python.exe' -B -m pytest --noconftest -p no:cacheprovider -q tests/test_plivo.py tests/test_plivo_stream.py tests/test_outbound_pipeline_routing.py` -> **75 passed, 14 warnings, 40.42s**.
- `pip check` -> “No broken requirements found.” `git diff --check` -> no whitespace errors; Git emitted only existing LF/CRLF conversion warnings.
- `apps/api/tests/conftest.py` contains Docker preflight and database `TRUNCATE`/Redis cleanup, so it was deliberately not loaded. No DB, Redis, Docker, network, provider, or external model tests were run.
- Tests cover signatures, XML, stream identity/replay/claim, mock serializer/pipeline and outbound routing. They do not establish Plivo-generated signature compatibility, public callback/WSS ingress, real STT/LLM, Kokoro runtime warmup in the container, two-way media, real caller experience, Celery crash recovery, or legal consent compliance.
- Full suite and current tests outside the three named focused modules are **UNVERIFIED**. Model-lifecycle, migration-on-real-schema, concurrent real Redis, task redelivery and cleanup/retention coverage remain gaps.

## 13. Code quality

- Code is organized by routes/services/providers/models, with type hints and structured logs in many core paths.
- Existing generic voice modules still contain Groq, Faster-Whisper, Chatterbox and IndicF5 implementations; the new Plivo stream itself uses mock STT/LLM and explicit Kokoro. The TTS factory still supports/falls back to Chatterbox for unrelated/local voice paths. Evidence: [`plivo_stream.py`](./apps/api/app/voice_pipeline/plivo_stream.py#L281), [`tts/base.py`](./apps/api/app/providers/voice/tts/base.py#L66), [`tts/base.py`](./apps/api/app/providers/voice/tts/base.py#L83).
- Several schemas use Pydantic v1-style inner `Config` (test warning); old local voice-test orchestration remains active and is exposed by an unauthenticated endpoint. API tree includes 163 files; full frontend tree is under `apps/web` (not `apps/web/src`).
- No broad formatting/refactor was performed. The working tree includes large user-authored deletions and edits; audit did not clean or normalize them.

## 14. Git state

- Branch: `main`, tracking `origin/main`; backup branch `backup-pre-cleanup` also exists. Four reachable commits were shown in the last-30 history query. Recent history includes setup/handler commits; the current HEAD is `5365b18`.
- Before creating this report: 71 tracked paths changed (including deletions) and 7 untracked files; `git diff --stat` showed 71 changed paths, 871 insertions and 6,489 deletions. The current changes include the Pipecat migration and legacy removals and must be preserved.
- `.env` and app-local environment files are ignored/untracked; no `.env` file was found in tracked paths. A heuristic secret-assignment search over the latest 30 commits found zero matches, but does not replace dedicated secret scanning.
- The only audit-created file is `PROJECT_AUDIT.md`; it is intentionally untracked. No stage, commit, stash, reset or checkout was performed.

## 15. Deployment readiness

**Not ready for production calls.** Local mode fails the Plivo-only guard; STT and LLM are mocks; direct dial bypasses eligibility; model assets are present on the host but runtime warmup was not observed; DB migration state, Docker images, service health, callback routing, Plivo token scope, signature delivery, WSS connectivity and RTP/audio reception are not verified. The worker/scheduler can process real scheduled calls once started, so do not start them until queued jobs and eligibility are reviewed. Normal `docker compose up -d` includes the `migrate` dependency and starts worker/scheduler; it was not run. No provider billing/call action occurred.

## Redis/Celery/Kombu pin verdict

`redis==6.1.0` in source is aligned with the reported Kombu 5.7.0 Redis transport minimum and is the right immediate pin. Current `.venv312` remains at redis 5.0.8, so source pin != installed environment. The Compose image was not inspected and build was not run. `pip check` passing does not negate a runtime transport version guard. Kombu is indirect, and voice packages remain partly unpinned; lock and image verification remain release gates.

## What is working well

- Clear single registered telephony adapter in the current source is Plivo; unknown provider selection fails closed.
- Plivo answer XML and WSS route have provider signature, internal call signature, nonce replay protection, identity checks, active-call checks and Redis stream ownership.
- Pipecat stream uses the existing Kokoro provider and Plivo μ-law/8 kHz serializer path; Kokoro model files exist in the expected host mount directory.
- Scheduled call path has an explicit eligibility engine, bounded job queue schema, row locking and unique idempotency key.
- Focused Plivo/stream/routing tests pass offline; migrations are numbered with 0007 correctly following 0006 in source.
- Password reset token hashing/expiry and tenant-scoped query patterns exist; integration OAuth tokens are modeled encrypted.

## Top 10 prioritized action plan

1. **(M)** Close `/calls/dial` eligibility/DNC/consent bypass; use the same atomic eligibility gate and direct-call idempotency protection as scheduled calls.
2. **(M)** Resolve `.env` telephony mode only after confirming approval/config intent; keep credentials untouched and validate the active public origin/signature account scope separately.
3. **(L)** Decide/approve real STT and LLM inference; implement Hindi/English/Hinglish-capable providers, streaming and real barge-in; mocks are protocol-only.
4. **(M)** Secure or disable `/voice/ws/test` in non-development deployments; add WebSocket auth, tenant authorization and connection limits.
5. **(M)** Narrow API-key roles and test route permissions; avoid treating integration API keys as admin users.
6. **(M)** Redact query strings and phone numbers from logs/audit payloads; set transcript/recording access, retention and deletion policies.
7. **(M)** Add durable `dial_call` lease recovery, bounded retry with provider idempotency, and concurrent scheduler protection; set explicit task timeouts.
8. **(M)** Separate migrations from routine Compose startup; review DB revision before any migration.
9. **(M)** Pin/lock the full Python dependency graph, install redis 6.1.0 in the actual env/image, and validate with the exact Docker build path when authorized.
10. **(L)** Run service/runtime acceptance after approval: DB/Redis readiness, Kokoro warmup, Plivo callback/WSS, two-way audio, worker recovery, legal compliance, monitoring/alerts and controlled live call.

## Open questions for the owner

- Is `/calls/dial` intended to allow arbitrary direct numbers, or only consented CRM leads?
- What evidence source and retention period will establish consent, DND screening, recording notice and opt-out handling?
- Which approved real STT/LLM provider/model or self-hosted arrangement will replace mocks, and what privacy/cost terms apply?
- Is `.env` configured for the intended primary Plivo account and the correct caller ID, and has the public HTTPS/WSS endpoint been validated independently?
- Is the current database already at migration 0007? This cannot be answered without an approved read-only DB check.
- Are queued call jobs safe to execute before starting the Celery worker/scheduler?

## UNVERIFIED items

- Docker Desktop, current containers/images, Compose interpolation validity, image-installed redis/Kombu/Pipecat versions, and actual backend/worker/scheduler health.
- PostgreSQL/Redis runtime reachability, schema current revision, migration application status, data backup/restore and production indexes.
- Public HTTPS/WSS callback reachability, Plivo-generated signature/header/token behavior and correct account scope.
- Kokoro process warmup/synthesis in the current container; model files are present on host only.
- Real bidirectional audio, STT/LLM answer quality/latency, caller interruption and cleanup under disconnect.
- Inbound Plivo call support, CRM/webhook provider behavior, full Celery retries and worker-crash recovery.
- Current TRAI/DND legal obligations and external vulnerability/CVE status.
- Exact cause of previously stalled Docker build; only dependency/build characteristics were inspected.

## Handoff Brief

1. **Project:** VoxAI/AI-Final-Voice-Agent, multi-tenant CRM/lead/call management product; current working tree is mid-migration to Plivo + Pipecat + Kokoro.
2. **Stack:** Next.js (`apps/web`), FastAPI (`apps/api/app/main.py`), PostgreSQL/pgvector, Redis, SQLAlchemy/Alembic, Celery worker + Beat, Plivo Voice API, Pipecat 1.15, Kokoro ONNX.
3. **Compose services:** `postgres`, `redis`, `migrate`, `backend`, `worker`, `scheduler`, `frontend`; optional Prometheus/Grafana. Backend/worker/scheduler share `apps/api` image/context.
4. **Legacy:** Current working tree deletes Asterisk/ARI/custom RTP and legacy SIP provider files; preserve the user’s pre-existing changes. No Asterisk service is in current Compose.
5. **Outbound paths:** direct manager route `POST /api/v1/calls/dial` calls Plivo directly; lead queue route `POST /api/v1/leads/{id}/call` schedules through Celery and eligibility. Direct route currently bypasses eligibility.
6. **Stream path:** Plivo answer XML -> signed WSS `/api/v1/plivo/stream/{call_id}` -> Pipecat serializer/transport -> mock STT -> mock LLM -> existing Kokoro -> Plivo. Mock STT does not transcribe speech.
7. **Security:** Plivo V3 + internal signatures, Redis nonce replay protection, provider-call mapping and per-call lease exist. Main token override is optional in config; actual Plivo account token scope is unverified.
8. **Config status:** `.env` values were never printed. Local telephony mode is not `plivo` (outbound guard blocks); stream/mock/Kokoro/HTTPS-shaped settings are set; provider validity/public reachability unverified.
9. **Models/data:** calls, numbers, call events, transcript text/segments, analysis and recording metadata are represented. Migration source head is 0007 (`end_reason` TEXT); live DB revision unverified.
10. **Redis dependency:** source now pins `redis==6.1.0`; current `.venv312` has Redis 5.0.8 / Celery 5.4.0 / Kombu 5.7.0; `pip check` passes but runtime Redis guard still matters. Docker image unverified.
11. **Kokoro assets:** both configured host assets exist under `models/kokoro`; Compose mounts them read-only into backend. Runtime warmup not verified.
12. **Safe focused tests:** from `apps/api`, run with root `.venv312` and `--noconftest -p no:cacheprovider`; three Plivo/stream/routing files passed 75 tests. Normal `conftest.py` performs Docker preflight and DB/Redis destructive cleanup; do not load casually.
13. **Local URL convention:** frontend `http://localhost:3000`; backend `http://127.0.0.1:8001`; `/health` is liveness, `/ready` checks DB/Redis. Runtime availability was not checked.
14. **Startup warning:** `docker compose up -d` includes migration service and starts Celery worker/Beat; do not run until migration state and pending call queue are reviewed/approved.
15. **No live validation:** no Docker, DB, migrations, provider calls, or real telephone calls were performed in this audit.
16. **Top blocker:** direct outbound eligibility safety, invalid current telephony mode, mocked inference, dependency mismatch and unverified runtime prevent production readiness.
17. **Working-tree rule:** 71 tracked paths + 7 untracked paths were already modified/untracked before this report; do not reset, stash, stage or overwrite them. `PROJECT_AUDIT.md` is the only audit-created file.
18. **Next safe work:** fix and test direct eligibility/idempotency, secure public voice test, verify source dependency pin in a clean offline env/image only when authorized, then separately validate migration/runtime and public Plivo stream.
