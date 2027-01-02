"""The client for DynamoDB Local."""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient


def build_local_dynamodb_client(
    endpoint: str = "http://127.0.0.1:18000", max_connections: int = 32
) -> DynamoDBClient:
    """A client for DynamoDB Local. The credentials are dummies, so it cannot reach AWS."""
    return boto3.client(
        "dynamodb",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",  # noqa: S106 - a dummy; DynamoDB Local accepts any key
        config=Config(max_pool_connections=max_connections, retries={"mode": "standard"}),
    )
