"""Clients for real AWS. Credentials and Region come from the environment."""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_sqs import SQSClient

# The defaults wait a minute, so one stuck connection could use up a function's time.
_CONFIG = Config(
    connect_timeout=2,
    read_timeout=5,
    retries={"mode": "standard", "total_max_attempts": 5},
    max_pool_connections=32,
)


def dynamodb_client() -> DynamoDBClient:
    return boto3.client("dynamodb", config=_CONFIG)


def sqs_client() -> SQSClient:
    return boto3.client("sqs", config=_CONFIG)


def s3_client() -> S3Client:
    return boto3.client("s3", config=_CONFIG)
