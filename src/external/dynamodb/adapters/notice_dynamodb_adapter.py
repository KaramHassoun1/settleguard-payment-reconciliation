"""The notices of the provider in DynamoDB.

Each is stored whole in two items. One is found by the ID, the other by its day, so that the newest
ones are read without a scan and without a second look for each.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Any

from domain.models.errors import FactConflictError
from domain.models.events import Notice
from domain.ports.notice_reader_port import NoticeReaderPort
from domain.ports.notice_recorder_port import NoticeRecorderPort
from external.dynamodb.adapters.items import from_fields, key
from external.dynamodb.client.transactions import Item, write_transaction

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

_BY_DAY = "NOTICES"


class NoticeDynamoDbAdapter(NoticeRecorderPort, NoticeReaderPort):
    def __init__(
        self,
        client: DynamoDBClient,
        table: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._table = table
        self._sleep = sleep

    def add_notice(self, notice: Notice) -> bool:
        fields = from_fields(notice)
        actions: list[TransactWriteItemTypeDef] = [
            # First, because a repeat is recognised by it.
            {
                "Put": {
                    "TableName": self._table,
                    "Item": {**_id_key(notice.notice_id), **fields},
                    "ConditionExpression": "attribute_not_exists(pk)",
                    "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
                }
            },
            # Without a condition: its key holds the ID, so it is new if the first item is.
            {"Put": {"TableName": self._table, "Item": {**_day_key(notice), **fields}}},
        ]
        refusal = write_transaction(self._client, actions, self._sleep)
        if refusal is None:
            return True
        if _to_notice(refusal.stored) != notice:
            raise FactConflictError(
                f"notice {notice.notice_id} is already recorded with other content"
            )
        return False

    def find_notice(self, notice_id: str) -> Notice | None:
        response = self._client.get_item(
            TableName=self._table, Key=_id_key(notice_id), ConsistentRead=True
        )
        return _to_notice(response["Item"]) if "Item" in response else None

    def list_newest_notices(
        self, first: date | None, last: date | None, limit: int
    ) -> list[Notice]:
        first, last = first or date.min, last or date.max
        if first > last:
            # DynamoDB refuses a span that ends before it starts.
            return []
        found = self._between(first, last, limit, backwards=True)
        newest_first = sorted(found, key=lambda n: (-n.notice_date.toordinal(), n.notice_id))
        if len(found) < limit:
            return newest_first
        # Backwards, the highest IDs of a day come first. So of the oldest day, which the limit may
        # have cut, the lowest ones are read again.
        oldest = newest_first[-1].notice_date
        later = [notice for notice in newest_first if notice.notice_date > oldest]
        return later + self._between(oldest, oldest, limit - len(later), backwards=False)

    def _between(self, first: date, last: date, limit: int, *, backwards: bool) -> list[Notice]:
        """Up to `limit` notices of these days, by day and ID."""
        # A sort key is a date, "#" and an ID. "$" is the character after "#", so the end is above
        # every key with the date `last` and below every later one.
        pages = self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="pk = :pk AND sk BETWEEN :start AND :end",
            ExpressionAttributeValues={
                ":pk": {"S": _BY_DAY},
                ":start": {"S": f"{first.isoformat()}#"},
                ":end": {"S": f"{last.isoformat()}$"},
            },
            ScanIndexForward=not backwards,
            ConsistentRead=True,
            PaginationConfig={"MaxItems": limit, "PageSize": limit},
        )
        return [_to_notice(item) for page in pages for item in page["Items"]]


def _id_key(notice_id: str) -> dict[str, Any]:
    return key(f"NOTICE#{notice_id}", "NOTICE")


def _day_key(notice: Notice) -> dict[str, Any]:
    return key(_BY_DAY, f"{notice.notice_date.isoformat()}#{notice.notice_id}")


def _to_notice(item: Item) -> Notice:
    return Notice(
        notice_id=item["notice_id"]["S"],
        notice_date=date.fromisoformat(item["notice_date"]["S"]),
        subject=item["subject"]["S"],
        text=item["text"]["S"],
    )
