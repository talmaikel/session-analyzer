"""S3 helper for SeaweedFS (S3-compatible gateway)."""

import logging

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from common.config import Settings
from common.retry import retry_with_backoff

log = logging.getLogger(__name__)


def get_s3_client(settings: Settings) -> BaseClient:
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(
            s3={"addressing_style": "path"},  # SeaweedFS uses path-style buckets
            connect_timeout=3,
            read_timeout=10,
            retries={"max_attempts": 1},
        ),
    )


def ensure_bucket(client: BaseClient, bucket: str) -> None:
    """Create the bucket if it does not exist, retrying while SeaweedFS starts."""

    def _ensure() -> None:
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in ("404", "NoSuchBucket", "NotFound"):
                raise
            client.create_bucket(Bucket=bucket)
            log.info("created S3 bucket %s", bucket)

    retry_with_backoff(_ensure, f"ensure S3 bucket {bucket}")


def check_bucket(client: BaseClient, bucket: str) -> None:
    """Raise if the bucket is not reachable (used by health checks)."""
    client.head_bucket(Bucket=bucket)
