# session-analyzer

Backend that helps a psychologist review a therapy session. Four Python services
(api, media_worker, transcription_worker, analysis_worker) exchange jobs through
RabbitMQ and store files in SeaweedFS (S3 API).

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
docker run --rm -v "$PWD":/src -w /src -e PYTHONPATH=/src:/src/services python:3.12-slim sh -c \
  "pip install -q -r services/api/requirements.txt -r services/api/requirements-dev.txt \
   -r services/transcription_worker/requirements.txt \
   && python -m pytest -q common/tests services/api/tests services/transcription_worker/tests \
      services/analysis_worker/tests"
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
| GET | `/sessions/{job_id}/transcript` | The transcript once ready (`409` before); each turn has a `link` to that moment in the YouTube video |
| POST | `/sessions/{job_id}/roles` | Confirm which speaker is the client and which the therapist; queues the analysis |
| GET | `/sessions/{job_id}/result` | The analysis result once finished (`409` before, with the reason if failed) |
| GET | `/sessions/{job_id}/clip-url` | Time-limited link to the stored clip |
| GET | `/topics?q=<text>` | Findings whose topic matches, across your own analysed sessions, with session title, feeling, quote, times and link |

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
- `media_kind`: attach either the **full video** (`full_video`: the media worker cuts
  `excerpt_start` .. `excerpt_start + excerpt_duration` from it) or a **pre-cut clip**
  (`clip`: already trimmed to the excerpt, used as supplied).
- Turn `start` / `end`: seconds from the start of the excerpt. The playback link is
  `excerpt_start + start`: an excerpt at 02:00 with a turn at 00:15 opens the video at 02:15.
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

### Media worker

For each `media_jobs` message it downloads the upload from S3, checks it with
ffprobe, cuts the excerpt (full video) or keeps the clip, extracts mono FLAC audio,
stores the clip under `clips/` and the audio under `audio/`, reports the keys on
`job_events` (stage moves to `transcription`) and queues `transcription_jobs` with
the audio key. Problems are reported as a failed media stage with a reason, for
example `the excerpt starts at 00:01:30 but the uploaded video is only 00:01:00 long`.
Handlers run in a separate thread so long FFmpeg runs do not break the RabbitMQ heartbeat.

### Transcription worker

For each `transcription_jobs` message it sends the excerpt's audio to Deepgram
(pre-recorded API, `diarize=true`, `utterances=true`) and turns the utterances into
speaker turns: `id` (`t1`, `t2`, ...), `speaker` (`SPEAKER_0`, ...), `text`, `start`,
`end` in seconds from the start of the excerpt (consecutive utterances of one speaker
are merged). The transcript is stored in S3 and reported on `job_events`; the api
loads the turns and the job waits at stage `roles` for the owner to confirm who is
the client and who the therapist.

Cache: transcripts are also saved under a key made of the owner, the SHA-256 of the
uploaded file, the excerpt and the Deepgram settings. Submitting the same excerpt
again reuses it without calling Deepgram; the session shows
`"transcript_from_cache": true` and the worker logs `deepgram_calls=N cache_hits=M`.
Timeouts, rate limits and 5xx errors are retried with backoff; other errors fail the
job with a reason (never containing the key or transcript text).

### Analysis worker

For each `analysis_jobs` message it reads the stored transcript and the confirmed
roles, splits the turns into short overlapping exchanges (at most
`ANALYSIS_MAX_CALLS` model calls per job) and asks the model (OpenRouter,
`OPENROUTER_MODEL`) for JSON findings: a topic, the client's feeling (`mixed` and
`unclear` are allowed) and the ids of the client turns that show it.

`validate_findings` checks every item against this session's transcript and
rejects, with a reason, items that cite no client turn, cite an id that is not in
the session, or use a therapist turn as client evidence; valid items of the same
answer are kept. Quotes, speakers, times and playback links are then taken from
the stored transcript, never from the model's text. Findings are grouped by topic,
each mention keeping its own feeling in time order, so changes of feeling stay
visible. The result (findings and rejected items) is stored in S3 and served by
`GET /sessions/{job_id}/result`; the api also indexes it for `GET /topics`.

Queues: `media_jobs`, `transcription_jobs`, `analysis_jobs`, `job_events`.
Messages carry a `job_id` and S3 keys, never file contents. Workers report
progress on `job_events` (optionally with `clip_key`, `transcript_key` or
`result_key` pointing to their output in S3); the api applies those events to SQLite.
