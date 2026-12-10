"""Thin wrappers around S3 and RabbitMQ, so the routes can be tested with fakes."""

import json
import logging
import threading
from dataclasses import replace
from typing import Any, BinaryIO, Protocol

import pika.exceptions

from common.config import Settings
from common.rabbitmq import connect, declare_queues, publish
from common.storage import get_s3_client

log = logging.getLogger(__name__)


class Storage(Protocol):
    def upload_file(self, key: str, fileobj: BinaryIO, content_type: str | None) -> None: ...
    def put_json(self, key: str, data: Any) -> None: ...
    def get_json(self, key: str) -> Any: ...
    def presigned_get_url(self, key: str, expires_in: int) -> str: ...


class Publisher(Protocol):
    def publish(self, queue: str, message: dict[str, Any]) -> None: ...


class S3Storage:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        self.client = get_s3_client(settings)
        # Links for the user's browser must be signed for the address the browser uses.
        public = replace(settings, s3_endpoint_url=settings.s3_public_endpoint_url)
        self.public_client = get_s3_client(public)

    def upload_file(self, key: str, fileobj: BinaryIO, content_type: str | None) -> None:
        extra = {"ContentType": content_type} if content_type else None
        self.client.upload_fileobj(fileobj, self.bucket, key, ExtraArgs=extra)

    def put_json(self, key: str, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType="application/json")

    def get_json(self, key: str) -> Any:
        obj = self.client.get_object(Bucket=self.bucket, Key=key)
        return json.loads(obj["Body"].read())

    def presigned_get_url(self, key: str, expires_in: int) -> str:
        return self.public_client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_in
        )


class RabbitPublisher:
    """One long-lived publishing connection shared by request threads.

    pika connections are not thread-safe, so a lock serialises publishing.
    Publisher confirms make basic_publish wait until RabbitMQ has the message,
    so a 202 response means the job really is queued (even if no worker runs).
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.lock = threading.Lock()
        self.connection = None
        self.channel = None

    def _open(self) -> None:
        self.connection = connect(self.settings, retry=False)
        self.channel = self.connection.channel()
        self.channel.confirm_delivery()
        declare_queues(self.channel)

    def publish(self, queue: str, message: dict[str, Any]) -> None:
        with self.lock:
            for attempt in (1, 2):  # an idle connection may have been closed; reconnect once
                try:
                    if self.channel is None or self.channel.is_closed:
                        self._open()
                    publish(self.channel, queue, message)
                    return
                except pika.exceptions.AMQPError:
                    self.channel = None
                    if attempt == 2:
                        raise
                    log.warning("publish to %s failed, reconnecting", queue)
