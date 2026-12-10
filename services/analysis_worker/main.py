"""Analysis worker: consumes analysis_jobs.

For each job it reads the session's stored transcript and the confirmed roles,
asks the model about short exchanges (a few turns each, with roles and turn ids)
for topics and the client's feelings, keeps only findings whose citations check
out against the transcript, groups them by topic and saves the result in S3.
"""

import json
import logging
import os
from typing import Any

from analysis_worker.findings import group_by_topic, validate_findings, windows
from analysis_worker.llm import AnalysisError, CallLimitReached, OpenRouter
from common.config import load_settings
from common.rabbitmq import ANALYSIS_JOBS, Outbox
from common.storage import get_s3_client
from common.worker import run_worker

log = logging.getLogger("analysis_worker")

STAGE = "analysis"
settings = load_settings()
s3 = get_s3_client(settings)
MODEL = settings.openrouter_model or "google/gemini-3.1-flash-lite"
MAX_CALLS = int(os.environ.get("ANALYSIS_MAX_CALLS", "5"))


def read_json(key: str) -> Any:
    return json.loads(s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read())


def analyse(job_id: str, turns: list[dict], roles: dict[str, str]) -> dict[str, Any]:
    model = OpenRouter(settings.openrouter_api_key, MODEL, MAX_CALLS)
    parts = windows(turns, MAX_CALLS)
    kept, rejected, known_topics = [], [], []
    notes = []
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
    if not topics:
        notes.append("no finding could be supported by the client's words in this excerpt")
    return {
        "job_id": job_id,
        "model": MODEL,
        "model_calls": model.calls,
        "roles": roles,
        "topics": topics,
        "rejected": rejected,
        "notes": notes,
    }


def handle(outbox: Outbox, message: dict[str, Any]) -> None:
    job_id = message["job_id"]
    outbox.event(job_id, STAGE, "running")
    try:
        roles = message.get("roles") or {}
        if not message.get("transcript_key") or not roles.get("client") or not roles.get("therapist"):
            raise AnalysisError("the job message has no transcript_key or confirmed roles")
        turns = read_json(message["transcript_key"])["turns"]
        result = analyse(job_id, turns, roles)
        result_key = f"results/{job_id}.json"
        s3.put_object(Bucket=settings.s3_bucket, Key=result_key, ContentType="application/json",
                      Body=json.dumps(result, ensure_ascii=False).encode("utf-8"))
    except AnalysisError as exc:
        log.info("job %s: failed: %s", job_id, exc)
        outbox.event(job_id, STAGE, "failed", str(exc))
        return
    except Exception:
        log.exception("job %s: unexpected error", job_id)
        outbox.event(job_id, STAGE, "failed", "internal error during analysis; please try again")
        return

    # Counts only: no transcript text or model output in the logs.
    log.info("job %s: %d topics, %d findings kept, %d rejected, %d model calls", job_id,
             len(result["topics"]), sum(len(t["mentions"]) for t in result["topics"]),
             len(result["rejected"]), result["model_calls"])
    outbox.event(job_id, STAGE, "finished", result_key=result_key)


if __name__ == "__main__":
    run_worker("analysis_worker", ANALYSIS_JOBS, handle)
