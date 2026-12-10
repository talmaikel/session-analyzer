"""API service: owns the jobs database and exposes the HTTP interface."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from api import db
from api.adapters import Publisher, RabbitPublisher, S3Storage, Storage
from api.auth import parse_api_keys
from api.events import start_event_consumer
from api.routes import router, topics_router
from common.config import Settings, load_settings
from common.logging_setup import setup_logging
from common.rabbitmq import connect, declare_queues
from common.storage import check_bucket, ensure_bucket, get_s3_client
from common.tracing import setup_tracing

log = logging.getLogger("api")


def create_app(
    settings: Settings | None = None,
    storage: Storage | None = None,
    publisher: Publisher | None = None,
) -> FastAPI:
    """Build the app. Tests pass fake storage and publisher; production builds real ones
    at startup, after connecting to RabbitMQ and SeaweedFS."""
    settings = settings or load_settings()
    testing = storage is not None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("starting with %r", settings)
        app.state.api_keys = parse_api_keys(settings.api_keys)  # fail fast on bad config
        db.init_db(settings.sqlite_path)
        if not testing:
            connection = connect(settings)  # retries with backoff
            declare_queues(connection.channel())
            connection.close()
            ensure_bucket(get_s3_client(settings), settings.s3_bucket)
            app.state.storage = S3Storage(settings)
            app.state.publisher = RabbitPublisher(settings)
            start_event_consumer(settings, app.state.storage)
        log.info("ready, %d users configured", len(app.state.api_keys))
        yield

    app = FastAPI(title="session-analyzer", lifespan=lifespan)
    app.state.settings = settings
    app.state.storage = storage
    app.state.publisher = publisher
    app.include_router(router)
    app.include_router(topics_router)

    def _probe(check) -> dict:
        try:
            check()
            return {"reachable": True}
        except Exception as exc:  # noqa: BLE001
            return {"reachable": False, "error": type(exc).__name__}

    @app.get("/health")
    def health() -> JSONResponse:
        checks = {
            "rabbitmq": _probe(lambda: connect(settings, retry=False).close()),
            "s3": _probe(lambda: check_bucket(get_s3_client(settings), settings.s3_bucket)),
            "sqlite": _probe(lambda: db.check(settings.sqlite_path)),
        }
        ok = all(c["reachable"] for c in checks.values())
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ok" if ok else "degraded", "checks": checks},
        )

    return app


def _production_app() -> FastAPI:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    settings = load_settings()
    setup_logging(settings.log_level)
    setup_tracing("api", settings)
    app = create_app(settings)
    # A server span per HTTP request (not for /health, which is polled often).
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])
    return app


# uvicorn runs "api.main:app". Building it has no side effects; connections are made at startup.
app = _production_app()
