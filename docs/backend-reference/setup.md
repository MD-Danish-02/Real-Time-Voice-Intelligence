# Setup

```bash
git clone <repo> && cd AI-Final-Voice-Agent
cp .env.example .env          # set JWT_SECRET / ENCRYPTION_KEY
docker compose up -d --build  # postgres, redis, migrate, backend, worker, scheduler, frontend
```
* Compose's `migrate` service runs automatically when starting services that depend on it; review migration history before deployment.
* Optional demo data: `docker compose exec backend python seed.py` -> login `demo@example.com` / `DemoPass123!` (tenant name starts with "DEMO").
* Web: http://localhost:3000 - API docs: http://localhost:8001/docs - `/health`, `/ready`, `/metrics`.
* Telephony runs through Plivo bidirectional WSS and the FastAPI Pipecat route. There is no local Asterisk profile. Observability remains optional: `--profile observability`.

## Without Docker
Python 3.12 + Postgres 16 with the `vector` extension + Redis. `pip install -r apps/api/requirements.txt`, `alembic upgrade head`, `uvicorn app.main:app`, `celery -A app.workers.celery_app.celery_app worker` and `... beat`; web: `cd apps/web && npm i && npm run dev`.
Voice dependencies (Pipecat 1.15, Piper TTS, and local browser-test audio dependencies): `pip install -r apps/api/requirements-voice.txt`. For local execution, set `PIPER_VOICE_DIR` to a directory containing each configured Piper `.onnx` and adjacent `.onnx.json` file; Docker images bundle the configured Hindi and English voices under `/opt/piper/voices`.
