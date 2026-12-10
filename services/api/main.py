"""API service: owns the jobs database and exposes the HTTP interface."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from api import db
from api.events import start_event_consumer
from common.config import load_settings
from common.logging_setup import setup_logging
from common.rabbitmq import connect, declare_queues
from common.storage import check_bucket, ensure_bucket, get_s3_client

settings = load_settings()
setup_logging(settings.log_level)
log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("starting with %r", settings)
    db.init_db(settings.sqlite_path)

    connection = connect(settings)  # retries with backoff
    declare_queues(connection.channel())
    connection.close()

    ensure_bucket(get_s3_client(settings), settings.s3_bucket)
    start_event_consumer(settings)
    log.info("ready")
    yield


app = FastAPI(title="session-analyzer", lifespan=lifespan)


def _probe(check) -> dict:
    try:
        check()
        return {"reachable": True}
    except Exception as exc:  # noqa: BLE001
        return {"reachable": False, "error": type(exc).__name__}


def _check_rabbitmq() -> None:
    connect(settings, retry=False).close()


@app.get("/health")
def health() -> JSONResponse:
    checks = {
        "rabbitmq": _probe(_check_rabbitmq),
        "s3": _probe(lambda: check_bucket(get_s3_client(settings), settings.s3_bucket)),
        "sqlite": _probe(lambda: db.check(settings.sqlite_path)),
    }
    ok = all(c["reachable"] for c in checks.values())
    return JSONResponse(
        status_code=200 if ok else 503,
        content={"status": "ok" if ok else "degraded", "checks": checks},
    )
