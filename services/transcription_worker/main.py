"""Transcription worker: consumes transcription_jobs.

For each job it transcribes the excerpt's audio with Deepgram (with speaker labels),
stores the turns in S3 and reports transcript_key on job_events; the api then loads
the turns and waits for the owner to confirm speaker roles.

Cache: a transcript is saved under a key made of the owner, the source file's hash,
the excerpt and the Deepgram settings. The same user submitting the same excerpt
with the same settings again reuses it and makes no Deepgram call.
"""

import hashlib
import json
import logging
import os
import threading
from typing import Any

from botocore.exceptions import ClientError

from transcription_worker.deepgram import TranscriptionError, request_params, to_turns, transcribe
from common.config import load_settings
from common.rabbitmq import TRANSCRIPTION_JOBS, Outbox
from common.storage import get_s3_client
from common.worker import run_worker
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("transcription_worker")

STAGE = "transcription"
settings = load_settings()
s3 = get_s3_client(settings)
PARAMS = request_params(
    model=os.environ.get("DEEPGRAM_MODEL", "nova-3"),
    language=os.environ.get("DEEPGRAM_LANGUAGE", "en"),
)


class Counters:
    """Deepgram calls and cache hits since this worker started (shown in the logs)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.deepgram_calls = 0
        self.cache_hits = 0

    def add(self, hit: bool) -> str:
        with self.lock:
            if hit:
                self.cache_hits += 1
            else:
                self.deepgram_calls += 1
            return f"deepgram_calls={self.deepgram_calls} cache_hits={self.cache_hits}"


counters = Counters()


def cache_key(message: dict[str, Any]) -> str | None:
    """Same user + same source file + same excerpt + same settings -> same key."""
    parts = {
        "owner": message.get("owner"),
        "source_sha256": message.get("source_sha256"),
        "media_kind": message.get("media_kind"),
        "excerpt_start": message.get("excerpt_start"),
        "excerpt_duration": message.get("excerpt_duration"),
        "deepgram": PARAMS,
    }
    if not parts["owner"] or not parts["source_sha256"]:
        return None  # not enough to know it is the same excerpt: do not cache
    digest = hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
    return f"transcript-cache/{digest}.json"


def read_cache(key: str) -> list[dict[str, Any]] | None:
    try:
        obj = s3.get_object(Bucket=settings.s3_bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(obj["Body"].read())["turns"]


def put_json(key: str, data: Any) -> None:
    s3.put_object(Bucket=settings.s3_bucket, Key=key, ContentType="application/json",
                  Body=json.dumps(data, ensure_ascii=False).encode("utf-8"))


def handle(outbox: Outbox, message: dict[str, Any]) -> None:
    job_id = message["job_id"]
    span = trace.get_current_span()
    span.set_attribute("job.stage", STAGE)
    outbox.event(job_id, STAGE, "running")
    try:
        audio_key = message.get("audio_key")
        if not audio_key:
            raise TranscriptionError("the job message has no audio_key")
        key = cache_key(message)
        turns = read_cache(key) if key else None
        hit = turns is not None
        if not hit:
            audio = s3.get_object(Bucket=settings.s3_bucket, Key=audio_key)["Body"].read()
            response = transcribe(audio, "audio/flac", settings.deepgram_api_key, PARAMS)
            turns = to_turns(response)
            if key:
                put_json(key, {"turns": turns, "settings": PARAMS})
        transcript_key = f"transcripts/{job_id}.json"
        put_json(transcript_key, {"job_id": job_id, "turns": turns})
    except TranscriptionError as exc:
        log.info("job %s: failed: %s", job_id, exc)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, str(exc)))
        outbox.event(job_id, STAGE, "failed", str(exc))
        return
    except Exception:
        log.exception("job %s: unexpected error", job_id)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, "internal error"))
        outbox.event(job_id, STAGE, "failed", "internal error during transcription; please submit it again")
        return

    span.set_attributes({"transcript.cache_hit": hit, "transcript.turns": len(turns)})
    stats = counters.add(hit)
    speakers = len({t["speaker"] for t in turns})
    # Counts only: transcript text never goes to the logs.
    log.info("job %s: %d turns, %d speakers, %s (%s)", job_id, len(turns), speakers,
             "cache hit, no Deepgram call" if hit else "transcribed by Deepgram", stats)
    # The api loads the turns and moves the job to "roles / waiting" for the owner.
    outbox.event(job_id, STAGE, "finished", transcript_key=transcript_key, transcript_cache_hit=hit)


if __name__ == "__main__":
    run_worker("transcription_worker", TRANSCRIPTION_JOBS, handle)
