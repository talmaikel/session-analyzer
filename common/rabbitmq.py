"""RabbitMQ helper: connection with retry, queue declaration, publishing and consuming.

Follows the RabbitMQ "work queues" pattern: durable queues, persistent messages,
prefetch_count=1 for fair dispatch, and manual acknowledgement after handling.
"""

import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable

import pika
from pika.adapters.blocking_connection import BlockingChannel

from opentelemetry.trace import SpanKind, Status, StatusCode

from common.config import Settings
from common.retry import retry_with_backoff
from common.tracing import extract_context, inject_headers, tracer

_tracer = tracer(__name__)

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


def publish(
    channel: BlockingChannel, queue: str, message: dict[str, Any], headers: dict[str, str] | None = None
) -> None:
    """Publish a persistent JSON message to a queue. Every message must carry job_id.

    The current trace context goes into the message headers (W3C traceparent), so
    the consumer's span joins the same trace.
    """
    if not message.get("job_id"):
        raise ValueError("every message must carry a job_id field")
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=json.dumps(message).encode("utf-8"),
        properties=pika.BasicProperties(
            delivery_mode=pika.DeliveryMode.Persistent,  # == 2
            content_type="application/json",
            headers=headers if headers is not None else inject_headers(),
        ),
    )


def make_event(
    job_id: str, stage: str, status: str, error_reason: str | None = None, **outputs: str
) -> dict[str, Any]:
    """A job_events message. `outputs` are S3 keys of what the worker stored
    (clip_key, audio_key, transcript_key, result_key)."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    return {
        "job_id": job_id,
        "stage": stage,
        "status": status,
        "error_reason": error_reason,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **outputs,
    }


def publish_event(
    channel: BlockingChannel,
    job_id: str,
    stage: str,
    status: str,
    error_reason: str | None = None,
    **outputs: str,
) -> None:
    """Report job progress to the api through the job_events queue."""
    publish(channel, JOB_EVENTS, make_event(job_id, stage, status, error_reason, **outputs))


class Outbox:
    """What a handler uses to send messages while it works.

    The handler runs in its own thread (so long FFmpeg or API calls do not starve
    the connection's heartbeats), but a pika channel may only be used from the
    thread that owns the connection. So publish() hands the work to that thread
    with add_callback_threadsafe; messages are sent in order, before the ack.
    """

    def __init__(self, channel: BlockingChannel) -> None:
        self.channel = channel

    def publish(self, queue: str, message: dict[str, Any]) -> None:
        if not message.get("job_id"):
            raise ValueError("every message must carry a job_id field")
        # Capture the trace context here, in the handler's thread, where the job's span is current.
        headers = inject_headers()
        self.channel.connection.add_callback_threadsafe(lambda: publish(self.channel, queue, message, headers))

    def event(self, job_id: str, stage: str, status: str, error_reason: str | None = None, **outputs: str) -> None:
        self.publish(JOB_EVENTS, make_event(job_id, stage, status, error_reason, **outputs))


Handler = Callable[[Outbox, dict[str, Any]], None]


def consume(channel: BlockingChannel, queue: str, handler: Handler) -> None:
    """Consume a queue forever, one message at a time, acking after the handler returns.

    The handler runs in a separate thread while this thread keeps the connection
    alive. A message that is not valid JSON, has no job_id, or makes the handler
    raise is rejected without requeue so it cannot block the queue in a retry loop.
    """
    channel.basic_qos(prefetch_count=1)

    def on_message(ch: BlockingChannel, method, properties, body: bytes) -> None:
        try:
            message = json.loads(body)
            if not isinstance(message, dict) or not message.get("job_id"):
                raise ValueError("message has no job_id")
        except Exception:
            log.warning("rejecting a malformed message from %s", queue)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        errors: list[BaseException] = []
        parent = extract_context(properties.headers)

        def work() -> None:
            # One span per message, in the trace of the job that sent it.
            with _tracer.start_as_current_span(
                f"{queue} process",
                context=parent,
                kind=SpanKind.CONSUMER,
                attributes={"job.id": message["job_id"], "messaging.system": "rabbitmq",
                            "messaging.destination.name": queue},
            ) as span:
                try:
                    handler(Outbox(ch), message)
                except Exception as exc:  # noqa: BLE001 - reported below
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                    errors.append(exc)

        worker = threading.Thread(target=work, name=f"{queue}-handler", daemon=True)
        worker.start()
        while worker.is_alive():
            # Serves heartbeats and runs the publish callbacks queued by Outbox.
            ch.connection.process_data_events(time_limit=1)
        ch.connection.process_data_events(time_limit=0)  # flush the last publishes

        if errors:
            log.error("failed to handle job %s from %s: %s; rejecting it",
                      message["job_id"], queue, type(errors[0]).__name__,
                      exc_info=errors[0])
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return
        ch.basic_ack(delivery_tag=method.delivery_tag)

    channel.basic_consume(queue=queue, on_message_callback=on_message, auto_ack=False)
    channel.start_consuming()
