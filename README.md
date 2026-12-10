# session-analyzer

Backend that helps a psychologist review a therapy session. Four Python services
(api, media_worker, transcription_worker, analysis_worker) exchange jobs through
RabbitMQ and store files in SeaweedFS (S3 API). The workers are still stubs.

## Run

```bash
cp .env.example .env   # then fill in the values (API_KEYS: two test users)
docker compose up --build -d
curl http://localhost:8000/health
```

- API: http://localhost:8000 (interactive docs at `/docs`)
- RabbitMQ management UI: http://localhost:15672 (credentials from `.env`)

## Tests

```bash
docker run --rm -v "$PWD":/src -w /src/services python:3.12-slim sh -c \
  "pip install -q -r api/requirements.txt -r api/requirements-dev.txt && python -m pytest -q api/tests"
```

## API

Every request needs the header `X-API-Key: <key>`. The two test users and their
keys are configured in `.env` as `API_KEYS=user1:<key>,user2:<key>`. A user only
ever sees their own sessions; any other session id answers `404`.

| Method | Path | What it does |
|---|---|---|
| POST | `/sessions` | Submit a batch of sessions; returns a job id per valid item (`202`) |
| GET | `/sessions` | List your sessions with stage and status |
| GET | `/sessions/{job_id}` | Stage, status (`waiting/running/finished/failed`) and failure reason |
| GET | `/sessions/{job_id}/transcript` | The transcript once ready (`409` before) |
| POST | `/sessions/{job_id}/roles` | Confirm which speaker is the client and which the therapist; queues the analysis |
| GET | `/sessions/{job_id}/result` | The analysis result once finished (`409` before, with the reason if failed) |
| GET | `/sessions/{job_id}/clip-url` | Time-limited link to the stored clip |

### Submitting a batch

Send `multipart/form-data` with a text field `metadata` (JSON) and one file part
per audio/video file. Each media item names its file part in `file_field`; two
excerpts of the same video can point to the same file part. A batch of
transcripts only can also be sent as plain `application/json`.

```json
{"sessions": [
  {"title": "Session 12, opening", "youtube_url": "https://www.youtube.com/watch?v=abc123",
   "excerpt_start": 0, "excerpt_duration": 90,
   "input": {"type": "media", "media_kind": "clip", "file_field": "clip1"}},
  {"title": "Session 7", "youtube_url": "https://youtu.be/xyz789",
   "excerpt_start": 300, "excerpt_duration": 20,
   "input": {"type": "transcript",
             "turns": [{"speaker": "A", "start": 0, "end": 6, "text": "What brings you here?"},
                       {"speaker": "B", "start": 6, "end": 15, "text": "I feel stuck at work."}],
             "roles": {"client": "B", "therapist": "A"}}}
]}
```

- `excerpt_start` / `excerpt_duration`: seconds in the YouTube video.
- `media_kind`: `full_video` (the worker cuts the excerpt) or `clip` (already cut).
- Turn `start` / `end`: seconds from the start of the excerpt.
- A transcript with `roles` goes straight to analysis; without `roles` it waits
  for `POST /sessions/{job_id}/roles`.

Each item gets its own result, in request order. An item whose file is missing
comes back with `"error": "needs_attachment"` and a message naming the file part
to attach; the other items are still processed.

### Example requests (import into Requestly as cURL)

```bash
curl -X POST http://localhost:8000/sessions \
  -H "X-API-Key: <user1 key>" \
  -F 'metadata={"sessions":[{"title":"Session 12, opening","youtube_url":"https://www.youtube.com/watch?v=abc123","excerpt_start":0,"excerpt_duration":90,"input":{"type":"media","media_kind":"clip","file_field":"clip1"}}]}' \
  -F "clip1=@/path/to/clip.mp3"
```

```bash
curl -X POST http://localhost:8000/sessions \
  -H "X-API-Key: <user1 key>" -H "Content-Type: application/json" \
  -d '{"sessions":[{"title":"Session 7","youtube_url":"https://youtu.be/xyz789","excerpt_start":300,"excerpt_duration":20,"input":{"type":"transcript","turns":[{"speaker":"A","start":0,"end":6,"text":"What brings you here?"},{"speaker":"B","start":6,"end":15,"text":"I feel stuck at work."}]}}]}'
```

```bash
curl http://localhost:8000/sessions -H "X-API-Key: <user1 key>"
```

```bash
curl -X POST http://localhost:8000/sessions/<job_id>/roles \
  -H "X-API-Key: <user1 key>" -H "Content-Type: application/json" \
  -d '{"client":"B","therapist":"A"}'
```

## Layout

```
common/                         shared config, RabbitMQ and S3 helpers
services/api/                   FastAPI: auth, sessions endpoints, SQLite, job_events consumer
services/media_worker/          consumes media_jobs (FFmpeg)
services/transcription_worker/  consumes transcription_jobs (Deepgram)
services/analysis_worker/       consumes analysis_jobs (LLM via OpenRouter)
compose.yaml                    the whole stack
```

Queues: `media_jobs`, `transcription_jobs`, `analysis_jobs`, `job_events`.
Messages carry a `job_id` and S3 keys, never file contents. Workers report
progress on `job_events` (optionally with `clip_key`, `transcript_key` or
`result_key` pointing to their output in S3); the api applies those events to SQLite.
