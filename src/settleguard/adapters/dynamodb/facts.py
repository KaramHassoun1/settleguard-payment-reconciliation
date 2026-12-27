"""Facts and window state in DynamoDB.

Closing a window also writes a gate item into each of its shards, and a fact is only written while
its shard has no gate. Both are transactions, so every fact is either in before the close or
refused. There is a gate per shard so that parallel writers do not contend on a single item.
"""

import hashlib
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict
from typing import Any

from mypy_boto3_dynamodb import DynamoDBClient
from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

from settleguard.adapters.dynamodb.transactions import Item, transact
from settleguard.application.ports import AddResult, Fact
from settleguard.domain.errors import FactConflict
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed

# Spreads the facts of one window over several partitions, so that none of them is hot.
SHARDS = 16


class DynamoFactStore:
    """Implements the FactStore port."""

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

    def add(self, fact: Fact) -> AddResult:
        shard = _shard(fact.event_id)
        gate_is_absent: TransactWriteItemTypeDef = {
            "ConditionCheck": {
                "TableName": self._table,
                "Key": _gate_key(fact.window_id, shard),
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }
        # The fact first, so that a redelivery is recognised even after the close.
        actions = [self._put_if_absent(_from_fact(fact, shard)), gate_is_absent]
        refusal = transact(self._client, actions, self._sleep)
        if refusal is None:
            return AddResult.ADDED
        if refusal.action != 0:
            return AddResult.WINDOW_CLOSED
        if _to_fact(refusal.stored) != fact:
            raise FactConflict(f"{fact.event_id} is already recorded with other content")
        return AddResult.EXISTS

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
        response = self._client.get_item(
            TableName=self._table, Key=_window_key(window_id), ConsistentRead=True
        )
        item = response.get("Item")
        return None if item is None else _to_window(item)

    def mark_closed(self, event: WindowClosed) -> None:
        gates: list[TransactWriteItemTypeDef] = [
            {"Put": {"TableName": self._table, "Item": _gate_key(event.window_id, shard)}}
            for shard in range(SHARDS)
        ]
        actions = [self._put_if_absent(_from_window(event)), *gates]
        refusal = transact(self._client, actions, self._sleep)
        if refusal is None:
            return
        closed = _to_window(refusal.stored)
        if (closed.expected_captures, closed.expected_rows) != (
            event.expected_captures,
            event.expected_rows,
        ):
            raise FactConflict(f"window {event.window_id} is already closed with other counts")

    def _put_if_absent(self, item: Item) -> TransactWriteItemTypeDef:
        return {
            "Put": {
                "TableName": self._table,
                "Item": item,
                "ConditionExpression": "attribute_not_exists(pk)",
                "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
            }
        }

    def _query(self, window_id: str, **options: Any) -> Iterator[Item]:
        """Every fact of the window, from every page of every shard."""
        paginator = self._client.get_paginator("query")
        for shard in range(SHARDS):
            pages = paginator.paginate(
                TableName=self._table,
                KeyConditionExpression="pk = :pk AND begins_with(sk, :fact)",
                ExpressionAttributeValues={
                    ":pk": {"S": _partition(window_id, shard)},
                    ":fact": {"S": "FACT#"},
                },
                ConsistentRead=True,
                **options,
            )
            for page in pages:
                yield from page["Items"]


def _shard(event_id: str) -> int:
    return hashlib.sha256(event_id.encode()).digest()[0] % SHARDS


def _partition(window_id: str, shard: int) -> str:
    return f"FACT#{window_id}#{shard:02}"


def _gate_key(window_id: str, shard: int) -> dict[str, Any]:
    return {"pk": {"S": _partition(window_id, shard)}, "sk": {"S": "GATE"}}


def _window_key(window_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"WINDOW#{window_id}"}, "sk": {"S": "WINDOW"}}


def _from_fact(fact: Fact, shard: int) -> Item:
    return {
        "pk": {"S": _partition(fact.window_id, shard)},
        # The same key for both kinds, so that a capture and a row cannot share an event ID.
        "sk": {"S": f"FACT#{fact.event_id}"},
        "kind": {"S": "capture" if isinstance(fact, PaymentCaptured) else "row"},
        **_from_fields(fact),
    }


def _to_fact(item: Item) -> Fact:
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


def _from_window(event: WindowClosed) -> Item:
    return {**_window_key(event.window_id), **_from_fields(event)}


def _to_window(item: Item) -> WindowClosed:
    return WindowClosed(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        expected_captures=int(item["expected_captures"]["N"]),
        expected_rows=int(item["expected_rows"]["N"]),
    )


def _from_fields(event: Fact | WindowClosed) -> Item:
    """Event fields are all text or integers."""
    return {
        name: {"S": value} if isinstance(value, str) else {"N": str(value)}
        for name, value in asdict(event).items()
    }
