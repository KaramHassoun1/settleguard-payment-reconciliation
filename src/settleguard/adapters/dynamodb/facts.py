"""Facts and window state in DynamoDB.

Closing a window writes all of its gate items, and a fact is only written while its own gate is
absent. Both are transactions, so every fact is either in before the close or refused. Two
transactions that include the same gate at the same time conflict, even if both only check it, so
the facts of a window are spread over many gates.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from settleguard.adapters.dynamodb.transactions import Item, transact
from settleguard.application.ports import AddResult, Fact
from settleguard.domain.errors import FactConflict
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

# Spreads the facts of one window over several partitions, so that none of them is hot.
SHARDS = 16

# The most that fit in the transaction that closes a window: 100 actions, one for the window itself.
GATES = 99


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
        # Looked up first, because closing a window needs all of its gates at once, and repeated
        # facts that kept checking them would hold it up.
        stored = self._get(_fact_key(fact))
        if stored is not None:
            return _check_repeat(stored, fact)
        gate_is_absent: TransactWriteItemTypeDef = {
            "ConditionCheck": {
                "TableName": self._table,
                "Key": _gate_key(fact.window_id, _gate(fact.event_id)),
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }
        # The fact first, so that one stored since the lookup is recognised even after the close.
        actions = [self._put_if_absent(_from_fact(fact)), gate_is_absent]
        refusal = transact(self._client, actions, self._sleep)
        if refusal is None:
            return AddResult.ADDED
        if refusal.action != 0:
            return AddResult.WINDOW_CLOSED
        return _check_repeat(refusal.stored, fact)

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
        gates: list[TransactWriteItemTypeDef] = [
            {"Put": {"TableName": self._table, "Item": _gate_key(event.window_id, gate)}}
            for gate in range(GATES)
        ]
        actions = [self._put_if_absent(_from_window(event)), *gates]
        refusal = transact(self._client, actions, self._sleep)
        if refusal is None:
            return
        closed = _to_window(refusal.stored)
        if closed.expected_counts != event.expected_counts:
            raise FactConflict(f"window {event.window_id} is already closed with other counts")

    def _get(self, key: dict[str, Any]) -> Item | None:
        response = self._client.get_item(TableName=self._table, Key=key, ConsistentRead=True)
        return response.get("Item")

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


def _check_repeat(stored: Item, fact: Fact) -> AddResult:
    if _to_fact(stored) != fact:
        raise FactConflict(f"{fact.event_id} is already recorded with other content")
    return AddResult.EXISTS


def _shard(event_id: str) -> int:
    return hashlib.sha256(event_id.encode()).digest()[0] % SHARDS


def _gate(event_id: str) -> int:
    # Other bytes than the shard uses, so that the two are independent.
    return int.from_bytes(hashlib.sha256(event_id.encode()).digest()[1:3]) % GATES


def _partition(window_id: str, shard: int) -> str:
    return f"FACT#{window_id}#{shard:02}"


def _gate_key(window_id: str, gate: int) -> dict[str, Any]:
    return {"pk": {"S": f"GATE#{window_id}#{gate:02}"}, "sk": {"S": "GATE"}}


def _window_key(window_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"WINDOW#{window_id}"}, "sk": {"S": "WINDOW"}}


def _fact_key(fact: Fact) -> dict[str, Any]:
    return {
        "pk": {"S": _partition(fact.window_id, _shard(fact.event_id))},
        # The same key for both kinds, so that a capture and a row cannot share an event ID.
        "sk": {"S": f"FACT#{fact.event_id}"},
    }


def _from_fact(fact: Fact) -> Item:
    return {
        **_fact_key(fact),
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
