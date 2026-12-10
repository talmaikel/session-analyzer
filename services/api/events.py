"""Background thread that consumes job_events and updates SQLite."""

import logging
import threading
from typing import Any

from pydantic import ValidationError

from api import db
from api.adapters import Storage
from api.schemas import StoredTurn
from common.config import Settings
from common.rabbitmq import JOB_EVENTS, STATUSES, Outbox, connect, consume, declare_queues
from common.retry import retry_with_backoff

log = logging.getLogger(__name__)


def load_transcript(storage: Storage, key: str) -> list[dict[str, Any]]:
    """Read a worker's transcript from S3 and validate its turns."""
    data = storage.get_json(key)
    try:
        return [StoredTurn.model_validate(t).model_dump() for t in data["turns"]]
    except (KeyError, TypeError, ValidationError):
        raise ValueError("transcript in S3 is not in the expected format") from None


def load_findings(storage: Storage, key: str) -> list[dict[str, Any]]:
    """One row per mention of the analysis result (topic, feeling, cited turns, times)."""
    result = storage.get_json(key)
    try:
        return [
            {"topic": topic["topic"], "feeling": m["feeling"], "start": m["start"], "end": m["end"],
             "turn_ids": [e["turn_id"] for e in m["evidence"]]}
            for topic in result["topics"] for m in topic["mentions"]
        ]
    except (KeyError, TypeError):
        raise ValueError("analysis result in S3 is not in the expected format") from None


def handle_event(conn, storage: Storage, event: dict[str, Any]) -> None:
    if event.get("status") not in STATUSES:
        raise ValueError(f"invalid status in event for job {event['job_id']}")
    turns = None
    # The transcription worker reports where it stored the transcript; load it so the
    # owner can read it right away and confirm speaker roles.
    if event.get("transcript_key") and event["status"] == "finished":
        turns = load_transcript(storage, event["transcript_key"])
    findings = None
    # The analysis worker reports its result; index the findings for topic search.
    if event.get("result_key") and event["status"] == "finished":
        findings = load_findings(storage, event["result_key"])
    if not db.apply_event(conn, event, turns, findings):
        log.warning("event for unknown job %s ignored", event["job_id"])


def _run(settings: Settings, storage: Storage) -> None:
    # pika connections are not thread-safe, so this thread owns its own connection.
    conn = db.connect(settings.sqlite_path)

    def handle(_outbox: Outbox, event: dict[str, Any]) -> None:
        handle_event(conn, storage, event)

    def _connect_and_consume() -> None:
        connection = connect(settings)
        channel = connection.channel()
        declare_queues(channel)
        log.info("listening on %s", JOB_EVENTS)
        consume(channel, JOB_EVENTS, handle)

    while True:  # reconnect with backoff if RabbitMQ goes away
        retry_with_backoff(_connect_and_consume, "job_events consumer", max_attempts=1_000_000)


def start_event_consumer(settings: Settings, storage: Storage) -> threading.Thread:
    thread = threading.Thread(target=_run, args=(settings, storage), name="job-events", daemon=True)
    thread.start()
    return thread
