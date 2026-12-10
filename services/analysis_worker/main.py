"""Analysis worker: consumes analysis_jobs.

For each job it reads the session's stored transcript and the confirmed roles,
asks the model about short exchanges (a few turns each, with roles and turn ids)
for topics and the client's feelings, keeps only findings whose citations check
out against the transcript, groups them by topic, asks once more for up to three
follow-up questions (checked the same way) and saves the result in S3.

Cache: a result is saved under a key made of the owner, the transcript, the roles,
the prompts' version and the model settings. The same user submitting the same
excerpt with the same settings again gets it back with no model call; if only the
roles or a prompt change, the key changes and the analysis runs again on the
(already cached) transcript.
"""

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import ClientError

from analysis_worker.findings import group_by_topic, validate_findings, validate_questions, windows, TOO_LITTLE_EVIDENCE
from analysis_worker.llm import PROMPT_VERSION, AnalysisError, CallLimitReached, OpenRouter
from common.config import load_settings
from common.rabbitmq import ANALYSIS_JOBS, Outbox
from common.storage import get_s3_client
from common.worker import run_worker
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("analysis_worker")

STAGE = "analysis"
settings = load_settings()
s3 = get_s3_client(settings)
MODEL = settings.openrouter_model or "google/gemini-3.1-flash-lite"
MAX_CALLS = int(os.environ.get("ANALYSIS_MAX_CALLS", "5"))


class Counters:
    """Model calls and cache hits since this worker started (shown in the logs)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.model_calls = 0
        self.cache_hits = 0

    def add(self, calls: int, hit: bool) -> str:
        with self.lock:
            self.model_calls += calls
            self.cache_hits += int(hit)
            return f"model_calls={self.model_calls} cache_hits={self.cache_hits}"


counters = Counters()


def cache_key(owner: str | None, turns: list[dict], roles: dict[str, str],
              model: str = MODEL, prompt_version: str = PROMPT_VERSION, max_calls: int = MAX_CALLS) -> str | None:
    """Same user + same transcript + same roles + same prompts + same model settings -> same key."""
    if not owner:
        return None
    transcript_hash = hashlib.sha256(json.dumps(turns, sort_keys=True).encode()).hexdigest()
    parts = {"owner": owner, "transcript": transcript_hash, "roles": roles,
             "prompt_version": prompt_version, "model": model, "max_calls": max_calls}
    return "analysis-cache/" + hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest() + ".json"


def read_json(key: str) -> Any:
    return json.loads(s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read())


def read_cache(key: str) -> dict | None:
    try:
        return read_json(key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise


def put_json(key: str, data: Any) -> None:
    s3.put_object(Bucket=settings.s3_bucket, Key=key, ContentType="application/json",
                  Body=json.dumps(data, ensure_ascii=False).encode("utf-8"))


def analyse(turns: list[dict], roles: dict[str, str]) -> dict[str, Any]:
    model = OpenRouter(settings.openrouter_api_key, MODEL, MAX_CALLS)
    # One call is kept for the follow-up questions.
    parts = windows(turns, max(1, MAX_CALLS - 1))
    kept, rejected, known_topics, notes = [], [], [], []
    for window in parts:
        if not any(t["speaker"] == roles["client"] for t in window):
            continue  # no client turn: nothing to find
        try:
            answer = model.ask(window, roles, known_topics)
        except CallLimitReached as exc:
            notes.append(f"{exc}; later parts of the excerpt were not analysed")
            break
        if answer is None:
            rejected.append({"item": None, "reason": "the model answer was not valid JSON"})
            continue
        ok, bad = validate_findings(answer, turns, roles)
        kept += ok
        rejected += bad
        known_topics += [f["topic"] for f in ok if f["topic"] not in known_topics]

    topics = group_by_topic(kept, turns, roles)
    questions, questions_note = [], TOO_LITTLE_EVIDENCE
    if topics:
        try:
            answer = model.ask_questions(topics)
            questions, bad, questions_note = validate_questions(answer, turns, roles)
            rejected += bad
        except CallLimitReached:
            questions_note = "no model call was left for follow-up questions"
    else:
        notes.append("no finding could be supported by the client's words in this excerpt")
    return {
        "model": MODEL,
        "prompt_version": PROMPT_VERSION,
        "model_calls": model.calls,
        "roles": roles,
        "topics": topics,
        "follow_up_questions": questions,
        "follow_up_note": questions_note,
        "rejected": rejected,
        "notes": notes,
    }


def handle(outbox: Outbox, message: dict[str, Any]) -> None:
    job_id = message["job_id"]
    started_at = datetime.now(timezone.utc)
    span = trace.get_current_span()
    span.set_attributes({"job.stage": STAGE, "analysis.started_at": started_at.isoformat()})
    queued_at = message.get("queued_at")
    if queued_at:
        # How long the job waited in analysis_jobs (e.g. while this worker was offline).
        wait = (started_at - datetime.fromisoformat(queued_at)).total_seconds()
        span.set_attributes({"analysis.queued_at": queued_at, "analysis.wait_seconds": round(wait, 3)})
    span.add_event("analysis.started")
    outbox.event(job_id, STAGE, "running", started_at=started_at.isoformat())
    try:
        roles = message.get("roles") or {}
        if not message.get("transcript_key") or not roles.get("client") or not roles.get("therapist"):
            raise AnalysisError("the job message has no transcript_key or confirmed roles")
        roles = {"client": roles["client"], "therapist": roles["therapist"]}
        turns = read_json(message["transcript_key"])["turns"]
        key = cache_key(message.get("owner"), turns, roles)
        result = read_cache(key) if key else None
        hit = result is not None
        if not hit:
            result = analyse(turns, roles)
            if key:
                put_json(key, result)
        result = {**result, "job_id": job_id, "from_cache": hit,
                  "model_calls": 0 if hit else result["model_calls"]}  # calls made for this job
        result_key = f"results/{job_id}.json"
        put_json(result_key, result)
    except AnalysisError as exc:
        log.info("job %s: failed: %s", job_id, exc)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, str(exc)))
        outbox.event(job_id, STAGE, "failed", str(exc))
        return
    except Exception:
        log.exception("job %s: unexpected error", job_id)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, "internal error"))
        outbox.event(job_id, STAGE, "failed", "internal error during analysis; please try again")
        return

    calls = result["model_calls"]
    span.set_attributes({"analysis.cache_hit": hit, "analysis.model_calls": calls,
                         "analysis.findings": sum(len(t["mentions"]) for t in result["topics"])})
    stats = counters.add(calls, hit)
    # Counts only: no transcript text or model output in the logs.
    log.info("job %s: %d topics, %d findings, %d questions, %d rejected, %s (%s)", job_id,
             len(result["topics"]), sum(len(t["mentions"]) for t in result["topics"]),
             len(result["follow_up_questions"]), len(result["rejected"]),
             "cache hit, no model call" if hit else f"{calls} model calls", stats)
    outbox.event(job_id, STAGE, "finished", result_key=result_key, analysis_cache_hit=hit)


if __name__ == "__main__":
    run_worker("analysis_worker", ANALYSIS_JOBS, handle)
