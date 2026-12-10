"""RabbitMQ helper: connection with retry, queue declaration, publishing and consuming.

Follows the RabbitMQ "work queues" pattern: durable queues, persistent messages,
prefetch_count=1 for fair dispatch, and manual acknowledgement after handling.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

import pika
from pika.adapters.blocking_connection import BlockingChannel

from common.config import Settings
from common.retry import retry_with_backoff

log = logging.getLogger(__name__)

MEDIA_JOBS = "media_jobs"
TRANSCRIPTION_JOBS = "transcription_jobs"
ANALYSIS_JOBS = "analysis_jobs"
JOB_EVENTS = "job_events"
ALL_QUEUES = (MEDIA_JOBS, TRANSCRIPTION_JOBS, ANALYSIS_JOBS, JOB_EVENTS)

# Allowed job statuses (mirrors the CHECK constraint of the jobs table).
STATUSES = ("waiting", "running", "finished", "failed")


def connection_parameters(settings: Settings) -> pika.ConnectionParameters:
    return pika.ConnectionParameters(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        credentials=pika.PlainCredentials(settings.rabbitmq_user, settings.rabbitmq_password),
        heartbeat=60,
        blocked_connection_timeout=300,
    )


def connect(settings: Settings, retry: bool = True) -> pika.BlockingConnection:
    """Open a blocking connection; by default retry with backoff until RabbitMQ is up."""
    params = connection_parameters(settings)
    if not retry:
        return pika.BlockingConnection(params)
    return retry_with_backoff(lambda: pika.BlockingConnection(params), "connect to RabbitMQ")


def declare_queues(channel: BlockingChannel) -> None:
    """Declare every queue the stack uses. Idempotent, so every service may call it."""
    for queue in ALL_QUEUES:
        channel.queue_declare(queue=queue, durable=True)


def publish(channel: BlockingChannel, queue: str, message: dict[str, Any]) -> None:
    """Publish a persistent JSON message to a queue. Every message must carry job_id."""
    if not message.get("job_id"):
        raise ValueError("every message must carry a job_id field")
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=json.dumps(message).encode("utf-8"),
        properties=pika.BasicProperties(
            delivery_mode=pika.DeliveryMode.Persistent,  # == 2
            content_type="application/json",
        ),
    )


def publish_event(
    channel: BlockingChannel,
    job_id: str,
    stage: str,
    status: str,
    error_reason: str | None = None,
) -> None:
    """Report job progress to the api through the job_events queue."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    publish(
        channel,
        JOB_EVENTS,
        {
            "job_id": job_id,
            "stage": stage,
            "status": status,
            "error_reason": error_reason,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


Handler = Callable[[BlockingChannel, dict[str, Any]], None]


def consume(channel: BlockingChannel, queue: str, handler: Handler) -> None:
    """Consume a queue forever, one message at a time, acking after the handler returns.

    A message that is not valid JSON, has no job_id, or makes the handler raise is
    rejected without requeue so it cannot block the queue in a retry loop.
    """
    channel.basic_qos(prefetch_count=1)

    def on_message(ch: BlockingChannel, method, _properties, body: bytes) -> None:
        try:
            message = json.loads(body)
            if not isinstance(message, dict) or not message.get("job_id"):
                raise ValueError("message has no job_id")
            handler(ch, message)
        except Exception:
            log.exception("failed to handle message from %s; rejecting it", queue)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return
        ch.basic_ack(delivery_tag=method.delivery_tag)

    channel.basic_consume(queue=queue, on_message_callback=on_message, auto_ack=False)
    channel.start_consuming()
