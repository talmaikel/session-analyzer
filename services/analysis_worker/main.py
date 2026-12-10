"""Analysis worker: consumes analysis_jobs. Will analyse the transcript with an LLM through OpenRouter.

In this step it only connects, declares its queue and waits for messages.
"""

import logging
from typing import Any

from common.rabbitmq import Outbox, ANALYSIS_JOBS
from common.worker import run_worker

log = logging.getLogger("analysis_worker")


def handle(_outbox: Outbox, message: dict[str, Any]) -> None:
    # Business logic comes in a later step. Progress will be reported with
    # outbox.event(job_id, stage="analysis", status=...).
    log.info("received job %s", message["job_id"])


if __name__ == "__main__":
    run_worker("analysis_worker", ANALYSIS_JOBS, handle)
