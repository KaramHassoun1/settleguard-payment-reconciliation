"""The latest day in DynamoDB, in one item of its own."""

from __future__ import annotations

from contextlib import suppress
from datetime import date
from typing import TYPE_CHECKING

from domain.ports.calendar_port import CalendarPort
from external.dynamodb.adapters.items import key

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

_KEY = key("CALENDAR", "CALENDAR")


class CalendarDynamoDbAdapter(CalendarPort):
    def __init__(self, client: DynamoDBClient, table: str) -> None:
        self._client = client
        self._table = table

    def advance_to_day(self, day: date) -> None:
        # No transaction includes the item, so a plain write never meets one. The name `day` is
        # reserved in DynamoDB. As text, dates of this form have the order of the days.
        latest_day = {"S": day.isoformat()}
        # The condition fails if the same day is stored, or a later one. Then nothing is left to do.
        with suppress(self._client.exceptions.ConditionalCheckFailedException):
            self._client.put_item(
                TableName=self._table,
                Item={**_KEY, "latest_day": latest_day},
                ConditionExpression="attribute_not_exists(pk) OR latest_day < :day",
                ExpressionAttributeValues={":day": latest_day},
            )

    def find_latest_day(self) -> date | None:
        # Consistent, because a window that is posted while a day starts has to see that day.
        response = self._client.get_item(TableName=self._table, Key=_KEY, ConsistentRead=True)
        if "Item" not in response:
            return None
        return date.fromisoformat(response["Item"]["latest_day"]["S"])
