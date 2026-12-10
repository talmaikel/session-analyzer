"""Shared startup for the job workers: connect, declare, ensure bucket, consume."""

import logging

from common.config import load_settings
from common.logging_setup import setup_logging
from common.rabbitmq import Handler, connect, consume, declare_queues
from common.storage import ensure_bucket, get_s3_client
from common.retry import retry_with_backoff
from common.tracing import setup_tracing


def run_worker(name: str, queue: str, handler: Handler) -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    log = logging.getLogger(name)
    log.info("starting with %r", settings)
    setup_tracing(name, settings)

    ensure_bucket(get_s3_client(settings), settings.s3_bucket)

    def _connect_and_consume() -> None:
        connection = connect(settings)
        channel = connection.channel()
        declare_queues(channel)
        log.info("ready, waiting for messages on %s", queue)
        consume(channel, queue, handler)

    # If the connection drops later, reconnect with backoff instead of crashing.
    while True:
        retry_with_backoff(_connect_and_consume, f"{name} consume loop", max_attempts=1_000_000)
