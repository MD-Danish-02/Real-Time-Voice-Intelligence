# Testing
```bash
cd apps/api && pytest            # 47 tests, needs Postgres(vector)+Redis (TEST_DATABASE_URL, TEST_REDIS_URL)
cd apps/web && npm test          # 13 tests (vitest + Testing Library); npx tsc --noEmit; npm run build
```
Backend covers: eligibility rules, auth/refresh rotation/RBAC, tenant isolation, CRM sync, webhook signature/idempotency/replay, duplicate-call protection, pre-dial checks, Celery tasks, Plivo callbacks and stream security, Pipecat serializer/pipeline behavior with mocks, Piper adapter contracts, agent tools, analysis validation and SSRF/upload checks. Tests do not establish live Plivo reachability, hosted STT/LLM quality, real call audio, caller interruption over a provider connection, or production load/performance.
