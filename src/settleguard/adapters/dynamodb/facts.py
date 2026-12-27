"""Facts and window state in DynamoDB. Stores and fetches, and leaves the rules to the use cases."""

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from typing import Any

from botocore.exceptions import ClientError
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.application.ports import Fact
from settleguard.domain.errors import FactConflict
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed

# Spreads the facts of one window over several partitions, so that none of them is hot.
SHARDS = 16

type _Item = Mapping[str, Any]


class DynamoFactStore:
    """Implements the FactStore port."""

    def __init__(self, client: DynamoDBClient, table: str) -> None:
        self._client = client
        self._table = table

    def add(self, fact: Fact) -> bool:
        stored = self._put_if_absent(_from_fact(fact))
        if stored is None:
            return True
        _require_same(stored, fact)
        return False

    def contains(self, fact: Fact) -> bool:
        stored = self._get(_fact_key(fact))
        if stored is None:
            return False
        _require_same(stored, fact)
        return True

    def remove(self, fact: Fact) -> None:
        self._client.delete_item(TableName=self._table, Key=_fact_key(fact))

    def counts(self, window_id: str) -> tuple[int, int]:
        kinds = {"capture": 0, "row": 0}
        for item in self._query(window_id, ProjectionExpression="kind"):
            kinds[item["kind"]["S"]] += 1
        return kinds["capture"], kinds["row"]

    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        captures: list[PaymentCaptured] = []
        rows: list[SettlementRow] = []
        for item in self._query(window_id):
            fact = _to_fact(item)
            if isinstance(fact, PaymentCaptured):
                captures.append(fact)
            else:
                rows.append(fact)
        return captures, rows

    def closed_window(self, window_id: str) -> WindowClosed | None:
        item = self._get(_window_key(window_id))
        return None if item is None else _to_window(item)

    def mark_closed(self, event: WindowClosed) -> None:
        stored = self._put_if_absent(_from_window(event))
        if stored is None:
            return
        closed = _to_window(stored)
        if (closed.expected_captures, closed.expected_rows) != (
            event.expected_captures,
            event.expected_rows,
        ):
            raise FactConflict(f"window {event.window_id} is already closed with other counts")

    def _put_if_absent(self, item: _Item) -> _Item | None:
        """Write the item, or return the one that already has its key."""
        try:
            self._client.put_item(
                TableName=self._table,
                Item=item,
                ConditionExpression="attribute_not_exists(pk)",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            response: Any = error.response
            stored: _Item = response["Item"]
            return stored
        return None

    def _get(self, key: _Item) -> _Item | None:
        response = self._client.get_item(TableName=self._table, Key=key, ConsistentRead=True)
        return response.get("Item")

    def _query(self, window_id: str, **options: Any) -> Iterator[_Item]:
        """Every fact of the window, from every page of every shard."""
        paginator = self._client.get_paginator("query")
        for shard in range(SHARDS):
            pages = paginator.paginate(
                TableName=self._table,
                KeyConditionExpression="pk = :pk",
                ExpressionAttributeValues={":pk": {"S": _partition(window_id, shard)}},
                ConsistentRead=True,
                **options,
            )
            for page in pages:
                yield from page["Items"]


def _require_same(stored: _Item, fact: Fact) -> None:
    if _to_fact(stored) != fact:
        raise FactConflict(f"{fact.event_id} is already recorded with other content")


def _partition(window_id: str, shard: int) -> str:
    return f"FACT#{window_id}#{shard:02}"


def _fact_key(fact: Fact) -> dict[str, Any]:
    shard = hashlib.sha256(fact.event_id.encode()).digest()[0] % SHARDS
    # One key for both kinds of fact, so that a capture and a row cannot share an event ID.
    return {
        "pk": {"S": _partition(fact.window_id, shard)},
        "sk": {"S": f"FACT#{fact.event_id}"},
    }


def _window_key(window_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"WINDOW#{window_id}"}, "sk": {"S": "WINDOW"}}


def _from_fact(fact: Fact) -> _Item:
    kind = "capture" if isinstance(fact, PaymentCaptured) else "row"
    return {**_fact_key(fact), "kind": {"S": kind}, **_from_fields(fact)}


def _to_fact(item: _Item) -> Fact:
    if item["kind"]["S"] == "capture":
        return PaymentCaptured(
            event_id=item["event_id"]["S"],
            window_id=item["window_id"]["S"],
            payment_ref=item["payment_ref"]["S"],
            amount_minor=int(item["amount_minor"]["N"]),
            currency=item["currency"]["S"],
            expected_fee_minor=int(item["expected_fee_minor"]["N"]),
        )
    return SettlementRow(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        gross_minor=int(item["gross_minor"]["N"]),
        fee_minor=int(item["fee_minor"]["N"]),
        net_minor=int(item["net_minor"]["N"]),
        currency=item["currency"]["S"],
    )


def _from_window(event: WindowClosed) -> _Item:
    return {**_window_key(event.window_id), **_from_fields(event)}


def _to_window(item: _Item) -> WindowClosed:
    return WindowClosed(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        expected_captures=int(item["expected_captures"]["N"]),
        expected_rows=int(item["expected_rows"]["N"]),
    )


def _from_fields(event: Fact | WindowClosed) -> _Item:
    """Event fields are all text or integers."""
    return {
        name: {"S": value} if isinstance(value, str) else {"N": str(value)}
        for name, value in asdict(event).items()
    }
