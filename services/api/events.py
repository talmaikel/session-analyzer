"""Background thread that consumes job_events and updates SQLite."""

import logging
import threading
from typing import Any

from pika.adapters.blocking_connection import BlockingChannel

from api import db
from common.config import Settings
from common.rabbitmq import JOB_EVENTS, STATUSES, connect, consume, declare_queues
from common.retry import retry_with_backoff

log = logging.getLogger(__name__)


def _run(settings: Settings) -> None:
    # pika connections are not thread-safe, so this thread owns its own connection.
    conn = db.connect(settings.sqlite_path)

    def handle(_channel: BlockingChannel, event: dict[str, Any]) -> None:
        if event.get("status") not in STATUSES:
            raise ValueError(f"invalid status in event for job {event['job_id']}")
        if not db.apply_event(conn, event):
            log.warning("event for unknown job %s ignored", event["job_id"])

    def _connect_and_consume() -> None:
        connection = connect(settings)
        channel = connection.channel()
        declare_queues(channel)
        log.info("listening on %s", JOB_EVENTS)
        consume(channel, JOB_EVENTS, handle)

    while True:  # reconnect with backoff if RabbitMQ goes away
        retry_with_backoff(_connect_and_consume, "job_events consumer", max_attempts=1_000_000)


def start_event_consumer(settings: Settings) -> threading.Thread:
    thread = threading.Thread(target=_run, args=(settings,), name="job-events", daemon=True)
    thread.start()
    return thread
