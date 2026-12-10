"""Media worker: consumes media_jobs. Will extract and normalise audio with FFmpeg.

In this step it only connects, declares its queue and waits for messages.
"""

import logging
from typing import Any

from pika.adapters.blocking_connection import BlockingChannel

from common.rabbitmq import MEDIA_JOBS
from common.worker import run_worker

log = logging.getLogger("media_worker")


def handle(_channel: BlockingChannel, message: dict[str, Any]) -> None:
    # Business logic comes in a later step. Progress will be reported with
    # common.rabbitmq.publish_event(channel, job_id, stage="media", status=...).
    log.info("received job %s", message["job_id"])


if __name__ == "__main__":
    run_worker("media_worker", MEDIA_JOBS, handle)
