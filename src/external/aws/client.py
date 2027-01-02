"""Clients for real AWS. Credentials and Region come from the environment."""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_cloudformation import CloudFormationClient
    from mypy_boto3_cloudwatch import CloudWatchClient
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_logs import CloudWatchLogsClient
    from mypy_boto3_resourcegroupstaggingapi import ResourceGroupsTaggingAPIClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_sqs import SQSClient

# The defaults wait a minute, so one stuck connection could use up a function's time.
_CONFIG = Config(
    connect_timeout=2,
    read_timeout=5,
    retries={"mode": "standard", "total_max_attempts": 5},
    max_pool_connections=32,
)


def build_dynamodb_client() -> DynamoDBClient:
    return boto3.client("dynamodb", config=_CONFIG)


def build_sqs_client() -> SQSClient:
    return boto3.client("sqs", config=_CONFIG)


def build_s3_client() -> S3Client:
    return boto3.client("s3", config=_CONFIG)


# The clients below are for the check of a deployed stack. No function uses them.


def build_upload_client() -> S3Client:
    """For large files over the line of an office or a home, which can be slow or stall.

    The limit for connecting also holds for each piece that is sent. The one for reading holds for
    the wait for an answer, while the last pieces are still on their way.
    """
    return boto3.client("s3", config=_CONFIG.merge(Config(connect_timeout=60, read_timeout=60)))


def build_cloudformation_client() -> CloudFormationClient:
    return boto3.client("cloudformation", config=_CONFIG)


def build_cloudwatch_client() -> CloudWatchClient:
    return boto3.client("cloudwatch", config=_CONFIG)


def build_logs_client() -> CloudWatchLogsClient:
    return boto3.client("logs", config=_CONFIG)


def build_tagging_client() -> ResourceGroupsTaggingAPIClient:
    return boto3.client("resourcegroupstaggingapi", config=_CONFIG)
