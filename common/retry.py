"""Retry with exponential backoff, used while dependencies are still starting."""

import logging
import time
from typing import Callable, TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)


def retry_with_backoff(
    action: Callable[[], T],
    what: str,
    max_attempts: int = 30,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
) -> T:
    """Call action until it succeeds; wait 1s, 2s, 4s ... (capped) between attempts."""
    delay = base_delay
    for attempt in range(1, max_attempts + 1):
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready yet"
            if attempt == max_attempts:
                log.error("%s failed after %d attempts", what, attempt)
                raise
            log.warning(
                "%s failed (attempt %d/%d): %s; retrying in %.0fs",
                what, attempt, max_attempts, type(exc).__name__, delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
    raise RuntimeError("unreachable")
