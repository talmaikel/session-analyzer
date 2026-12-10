"""OpenTelemetry tracing shared by the api and the workers.

Spans are exported with OTLP over HTTP to New Relic when NEW_RELIC_LICENSE_KEY is
set (endpoint from OTEL_EXPORTER_OTLP_ENDPOINT). Without a key, spans are still
created and propagated, just not exported, so nothing fails.

Trace context travels between services in RabbitMQ message headers using the
W3C `traceparent` format, so one job can be followed from the API through every
worker. Spans carry ids and timings only: never keys, transcripts or clip URLs.
"""

import logging
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from common.config import Settings

log = logging.getLogger(__name__)
_configured = False


def setup_tracing(service_name: str, settings: Settings) -> None:
    """Install the tracer provider for this process (once)."""
    global _configured
    if _configured:
        return
    provider = TracerProvider(resource=Resource.create({
        "service.name": service_name,
        "service.namespace": "session-analyzer",
    }))
    if settings.new_relic_license_key and settings.otel_exporter_otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(
            endpoint=settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces",
            headers={"api-key": settings.new_relic_license_key},
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
        log.info("tracing: exporting spans to %s", settings.otel_exporter_otlp_endpoint)
    else:
        log.info("tracing: NEW_RELIC_LICENSE_KEY not set, spans are not exported")
    trace.set_tracer_provider(provider)
    _configured = True


def tracer(name: str) -> trace.Tracer:
    return trace.get_tracer(name)


def inject_headers(context: Context | None = None) -> dict[str, str]:
    """The current (or given) trace context as message headers: {"traceparent": ...}."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier, context=context)
    return carrier


def extract_context(headers: dict[str, Any] | None) -> Context:
    """The trace context carried by a message's headers (empty context if none)."""
    carrier = {k: v.decode() if isinstance(v, bytes) else str(v) for k, v in (headers or {}).items()}
    return propagate.extract(carrier)
