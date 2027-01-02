"""What only the notices in DynamoDB can get wrong."""

from datetime import date
from typing import Any

import pytest
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import Notice
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from tests.fakes import contents

pytestmark = pytest.mark.db

NOTICES = [Notice(f"N-{n}", date(2027, 1, 1), "New fee", "3.1% + 0.30") for n in range(3)]


def test_notices_are_read_consistently_and_no_more_than_asked_for(table_name: str) -> None:
    # DynamoDB Local always returns the latest data, so the requests are checked instead.
    reads: list[tuple[str, bool, int | None]] = []

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name != "TransactWriteItems":
            reads.append((model.name, params.get("ConsistentRead", False), params.get("Limit")))

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    store = NoticeDynamoDbAdapter(client, table_name)
    for notice in NOTICES:
        store.add_notice(notice)

    assert store.find_notice("N-1") == NOTICES[1]
    assert store.list_newest_notices(None, None, 2) == NOTICES[:2]

    # Backwards, and then the day that the limit cut.
    assert reads == [("GetItem", True, None), ("Query", True, 2), ("Query", True, 2)]


def test_the_item_with_the_id_is_written_first(table_name: str) -> None:
    # A repeat is recognised by it. A conflict on the other item could hide that, which DynamoDB
    # Local never reports, so the request is checked instead.
    written: list[list[str]] = []

    def record(params: dict[str, Any], **_: Any) -> None:
        written.append([action["Put"]["Item"]["pk"]["S"] for action in params["TransactItems"]])

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems", record)
    NoticeDynamoDbAdapter(client, table_name).add_notice(NOTICES[0])

    assert written == [["NOTICE#N-0", "NOTICES"]]


def test_a_notice_is_not_taken_for_a_part_of_the_ledger(
    client: DynamoDBClient, table_name: str
) -> None:
    NoticeDynamoDbAdapter(client, table_name).add_notice(NOTICES[0])
    assert not any(contents(LedgerDynamoDbAdapter(client, table_name)))
