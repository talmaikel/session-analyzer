"""One logging format for all services."""

import logging


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # pika is very chatty at INFO level.
    logging.getLogger("pika").setLevel(logging.WARNING)
