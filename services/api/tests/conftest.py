"""Test fixtures: the api with fake S3 and RabbitMQ and a temporary SQLite file."""

import io
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

# Make "api" (services/api) and "common" importable, like inside the container.
ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "services")]

from api.main import create_app  # noqa: E402
from common.config import Settings  # noqa: E402

USER1_KEY = "test-key-user1-0123456789"
USER2_KEY = "test-key-user2-0123456789"
USER1 = {"X-API-Key": USER1_KEY}
USER2 = {"X-API-Key": USER2_KEY}


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, Any] = {}

    def upload_file(self, key, fileobj, content_type) -> None:
        self.objects[key] = fileobj.read()

    def put_json(self, key, data) -> None:
        self.objects[key] = data

    def get_json(self, key):
        return self.objects[key]

    def presigned_get_url(self, key, expires_in) -> str:
        return f"http://s3.test/{key}?expires={expires_in}&signature=fake"


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []
        self.headers: list[dict] = []  # trace context the real publisher would put in the headers

    def publish(self, queue, message) -> None:
        from common.tracing import inject_headers

        self.messages.append((queue, message))
        self.headers.append(inject_headers())


@pytest.fixture(scope="session")
def spans():
    """Every span the tests create, kept in memory."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):  # importing api.main normally installs one
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def fakes():
    return FakeStorage(), FakePublisher()


@pytest.fixture
def client(tmp_path, fakes):
    storage, publisher = fakes
    settings = replace(
        Settings(),
        sqlite_path=str(tmp_path / "test.db"),
        api_keys=f"user1:{USER1_KEY},user2:{USER2_KEY}",
    )
    with TestClient(create_app(settings, storage=storage, publisher=publisher)) as c:
        yield c


def audio_file(name: str = "session.mp3") -> tuple[str, io.BytesIO, str]:
    return (name, io.BytesIO(b"ID3 fake audio bytes"), "audio/mpeg")
