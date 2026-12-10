"""Settings read from environment variables, shared by every service."""

import os
from dataclasses import dataclass, field, fields


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))

    # RabbitMQ
    rabbitmq_host: str = field(default_factory=lambda: _env("RABBITMQ_HOST", "rabbitmq"))
    rabbitmq_port: int = field(default_factory=lambda: int(_env("RABBITMQ_PORT", "5672")))
    rabbitmq_user: str = field(default_factory=lambda: _env("RABBITMQ_USER", "guest"))
    rabbitmq_password: str = field(default_factory=lambda: _env("RABBITMQ_PASSWORD", "guest"))

    # S3 (SeaweedFS)
    s3_endpoint_url: str = field(default_factory=lambda: _env("S3_ENDPOINT_URL", "http://seaweedfs:8333"))
    s3_access_key: str = field(default_factory=lambda: _env("S3_ACCESS_KEY"))
    s3_secret_key: str = field(default_factory=lambda: _env("S3_SECRET_KEY"))
    s3_bucket: str = field(default_factory=lambda: _env("S3_BUCKET", "sessions"))
    s3_region: str = field(default_factory=lambda: _env("S3_REGION", "us-east-1"))
    # Address the user's browser uses for time-limited clip links (signed for this host).
    s3_public_endpoint_url: str = field(
        default_factory=lambda: _env("S3_PUBLIC_ENDPOINT_URL", "http://localhost:8333")
    )
    clip_url_ttl_seconds: int = field(default_factory=lambda: int(_env("CLIP_URL_TTL_SECONDS", "900")))

    # API database
    sqlite_path: str = field(default_factory=lambda: _env("SQLITE_PATH", "/data/api.db"))
    # Test users of the api: "user_id:api_key,user_id:api_key"
    api_keys: str = field(default_factory=lambda: _env("API_KEYS"))

    # Tracing: OTLP export to New Relic (no export when the key is empty)
    otel_exporter_otlp_endpoint: str = field(
        default_factory=lambda: _env("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otlp.nr-data.net:4318")
    )
    new_relic_license_key: str = field(default_factory=lambda: _env("NEW_RELIC_LICENSE_KEY"))

    # External providers (only the worker that needs a key receives it)
    deepgram_api_key: str = field(default_factory=lambda: _env("DEEPGRAM_API_KEY"))
    openrouter_api_key: str = field(default_factory=lambda: _env("OPENROUTER_API_KEY"))
    openrouter_model: str = field(default_factory=lambda: _env("OPENROUTER_MODEL"))

    def __repr__(self) -> str:
        # Never print secrets: mask every field that holds a password or key.
        parts = []
        for f in fields(self):
            value = getattr(self, f.name)
            if any(word in f.name for word in ("password", "key")):
                value = "***" if value else ""
            parts.append(f"{f.name}={value!r}")
        return f"Settings({', '.join(parts)})"


def load_settings() -> Settings:
    return Settings()
