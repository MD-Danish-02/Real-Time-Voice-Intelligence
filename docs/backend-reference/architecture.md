# Architecture

Modular monolith (FastAPI) + Celery workers + Next.js web app. API routes call services, SQLAlchemy persists application state, and external systems are reached through provider adapters.

```mermaid
flowchart LR
  U[User] --> W[Next.js app] --> A[FastAPI API]
  A --> AUTH[JWT + Tenant + RBAC]
  A --> CRM[CRM service] & KN[Knowledge service]
  CRM --> L[(Local lead mirror)]
  L --> EL[Eligibility engine] --> Q[call_jobs queue] --> WK[Celery worker]
  WK --> TEL[Plivo Voice API]
  TEL --> XML[Authenticated FastAPI answer callback]
  XML --> STREAM[Bidirectional Plivo Stream over WSS]
  STREAM --> PC[FastAPI WebSocket + Pipecat]
  PC --> MOCK[Mock STT and mock LLM]
  MOCK --> PIPER[Piper Hindi/English TTS]
  PIPER --> STREAM
  PC --> AG[Agent tools]
  AG --> L
  WK --> AN[Call analysis] --> AUTO[Automation] --> CAL[Calendar] & WA[WhatsApp] & CRM
  A <-->|Redis pub/sub -> WebSocket| W
```

* **CRM = source of truth for CRM fields; PostgreSQL = operational truth.** Calls use the local mirror, never a live CRM call.
* **Tenant isolation**: `tenant_id` is only ever taken from the verified JWT (or, for webhooks, from the stored connection). Every query filters on it; vector search is `WHERE tenant_id = ...`; WebSocket channels are `events:<tenant_id>`.
* **Telephony**: Plivo Voice API is the only registered telephony provider. New outbound calls fail closed unless `TELEPHONY_PROVIDER_MODE=plivo` and the stream feature is enabled. No Asterisk, ARI, SIP, ExternalMedia or custom RTP is in this route.
* **AI stages**: the Plivo Pipecat stream uses explicitly configured STT/LLM adapters; Piper TTS uses the bundled Hindi Priyamvada and English Kristin voices. Hosted inference remains gated by configuration.
* **Duplicate-call protection (3 layers)**: Redis lock -> `call_jobs (tenant_id, idempotency_key)` unique -> partial unique index "one active job per lead" -> `SELECT ... FOR UPDATE SKIP LOCKED` in `dial_call` -> final eligibility re-check immediately before dialing.
