import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from uuid import uuid4

import boto3
import pytest
from botocore.exceptions import BotoCoreError
from moto import mock_aws
from mypy_boto3_dynamodb import DynamoDBClient

from domain.ports.calendar import Calendar
from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.exceptions import DynamoExceptions
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from external.dynamodb.adapters.notices import DynamoNotices
from external.dynamodb.adapters.table import create_table
from external.dynamodb.client.local import make_client
from tests.assembly import AnyExceptions, AnyFactStore, AnyLedger, AnyNotices
from tests.fakes import InMemoryCalendar, InMemoryFactStore, InMemoryLedger, InMemoryNotices


@pytest.fixture(scope="session")
def client() -> DynamoDBClient:
    client = make_client()
    with suppress(BotoCoreError):
        client.list_tables()
        return client
    pytest.fail(
        "Start DynamoDB Local: docker compose -f infra/local/compose.yaml up -d", pytrace=False
    )


@contextmanager
def temporary_table(client: DynamoDBClient) -> Iterator[str]:
    name = f"test-{uuid4().hex}"
    create_table(client, name)
    try:
        yield name
    finally:
        client.delete_table(TableName=name)


@pytest.fixture
def table_name(client: DynamoDBClient) -> Iterator[str]:
    with temporary_table(client) as name:
        yield name


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def ledger(request: pytest.FixtureRequest) -> AnyLedger:
    if request.param == "memory":
        return InMemoryLedger()
    # Looked up here so that the in-memory runs do not need Docker.
    return DynamoLedger(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture
def exceptions(request: pytest.FixtureRequest, ledger: AnyLedger) -> AnyExceptions:
    """Those that `ledger` opens and closes."""
    if isinstance(ledger, InMemoryLedger):
        return ledger.exception_store
    return DynamoExceptions(
        request.getfixturevalue("client"), request.getfixturevalue("table_name")
    )


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def facts(request: pytest.FixtureRequest) -> AnyFactStore:
    if request.param == "memory":
        return InMemoryFactStore()
    return DynamoFactStore(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def calendar(request: pytest.FixtureRequest) -> Calendar:
    if request.param == "memory":
        return InMemoryCalendar()
    return DynamoCalendar(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def notices(request: pytest.FixtureRequest) -> AnyNotices:
    if request.param == "memory":
        return InMemoryNotices()
    return DynamoNotices(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture
def no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Region, but no credentials, wherever the machine keeps real ones."""
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG"):
        monkeypatch.setenv(name, os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    # Nothing listens there. A request that is sent by mistake does not leave the machine.
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    # A session made earlier would keep the credentials and Region it found then.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


@pytest.fixture
def aws(no_credentials: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """S3 and SQS imitated inside this process, with dummy credentials that reach nothing."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    # The imitation answers for the real addresses only.
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    with mock_aws():
        yield
