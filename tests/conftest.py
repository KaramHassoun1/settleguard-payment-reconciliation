from collections.abc import Iterator
from contextlib import contextmanager, suppress
from uuid import uuid4

import pytest
from botocore.exceptions import BotoCoreError
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.client import create_table, make_client
from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.application.ports import FactStore, Ledger
from settleguard.domain.events import PaymentCaptured, SettlementRow
from settleguard.domain.journal import Entry, capture_entry, settlement_entry
from settleguard.domain.matching import Match
from settleguard.domain.refs import make_ref
from tests.fakes import InMemoryFactStore, InMemoryLedger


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
def ledger(request: pytest.FixtureRequest) -> Ledger:
    if request.param == "memory":
        return InMemoryLedger()
    # Looked up here so that the in-memory runs do not need Docker.
    return DynamoLedger(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def facts(request: pytest.FixtureRequest) -> FactStore:
    if request.param == "memory":
        return InMemoryFactStore()
    return DynamoFactStore(request.getfixturevalue("client"), request.getfixturevalue("table_name"))


@pytest.fixture
def captured() -> PaymentCaptured:
    return PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)


@pytest.fixture
def cap(captured: PaymentCaptured) -> Entry:
    return capture_entry(captured)


@pytest.fixture
def stl(captured: PaymentCaptured) -> Entry:
    row = SettlementRow("r1", "w1", captured.payment_ref, 1000, 30, 970, "USD")
    return settlement_entry(Match(captured, row))
