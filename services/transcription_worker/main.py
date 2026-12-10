"""Transcription worker: consumes transcription_jobs. Will transcribe audio with Deepgram.

In this step it only connects, declares its queue and waits for messages.
"""

import logging
from typing import Any

from pika.adapters.blocking_connection import BlockingChannel

from common.rabbitmq import TRANSCRIPTION_JOBS
from common.worker import run_worker

log = logging.getLogger("transcription_worker")


def handle(_channel: BlockingChannel, message: dict[str, Any]) -> None:
    # Business logic comes in a later step. Progress will be reported with
    # common.rabbitmq.publish_event(channel, job_id, stage="transcription", status=...).
    log.info("received job %s", message["job_id"])


if __name__ == "__main__":
    run_worker("transcription_worker", TRANSCRIPTION_JOBS, handle)
