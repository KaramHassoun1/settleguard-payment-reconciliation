"""What only the calendar in DynamoDB can get wrong."""

from typing import Any

import pytest
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from tests.fakes import WINDOW_DATE, contents

pytestmark = pytest.mark.db


def test_the_day_is_read_consistently(table_name: str) -> None:
    # DynamoDB Local always returns the latest data, so the request is checked instead.
    reads: list[tuple[str, bool]] = []

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        reads.append((model.name, params.get("ConsistentRead", False)))

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    CalendarDynamoDbAdapter(client, table_name).find_latest_day()
    assert reads == [("GetItem", True)]


def test_a_day_that_cannot_be_stored_is_an_error(client: DynamoDBClient) -> None:
    with pytest.raises(ClientError, match="ResourceNotFoundException"):
        CalendarDynamoDbAdapter(client, "no-table").advance_to_day(WINDOW_DATE)


def test_the_day_is_not_taken_for_a_part_of_the_ledger(
    client: DynamoDBClient, table_name: str
) -> None:
    CalendarDynamoDbAdapter(client, table_name).advance_to_day(WINDOW_DATE)
    assert not any(contents(LedgerDynamoDbAdapter(client, table_name)))
