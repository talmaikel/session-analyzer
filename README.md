# session-analyzer

Backend that helps a psychologist review a therapy session. Four Python services
(api, media_worker, transcription_worker, analysis_worker) exchange jobs through
RabbitMQ and store files in SeaweedFS (S3 API). This step contains the
infrastructure only.

## Run

```bash
cp .env.example .env   # then fill in the values
docker compose up --build -d
curl http://localhost:8000/health
```

- API: http://localhost:8000 (`GET /health`)
- RabbitMQ management UI: http://localhost:15672 (credentials from `.env`)

## Layout

```
common/                  shared config, RabbitMQ and S3 helpers
services/api/            FastAPI, SQLite jobs table, job_events consumer
services/media_worker/   consumes media_jobs (FFmpeg)
services/transcription_worker/  consumes transcription_jobs (Deepgram)
services/analysis_worker/       consumes analysis_jobs (LLM via OpenRouter)
compose.yaml             the whole stack
```

Queues: `media_jobs`, `transcription_jobs`, `analysis_jobs`, `job_events`.
Workers report progress on `job_events`; the api applies those events to SQLite.
