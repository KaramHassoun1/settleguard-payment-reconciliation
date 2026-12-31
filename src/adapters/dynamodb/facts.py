"""Facts and window state in DynamoDB.

Closing a window writes all of its gate items, and a fact is only written while its own gate is
absent. Both are transactions, so every fact is either in before the close or refused. Two
transactions that include the same gate at the same time conflict, even if both only check it, so
the facts of a window are spread over many gates.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict
from datetime import date
from typing import TYPE_CHECKING, Any

from adapters.dynamodb.transactions import Item, transact
from application.parts import Part, bucket_of
from application.ports import (
    AddResult,
    Fact,
    FactReader,
    FactRecorder,
    PartProgress,
    WindowState,
)
from domain.errors import FactConflict
from domain.events import PaymentCaptured, SettlementRow, WindowClosed

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import QueryOutputTypeDef, TransactWriteItemTypeDef

# Spreads the facts of one window over several partitions, so that none of them is hot.
SHARDS = 16

# The most that fit in the transaction that closes a window: 100 actions, one for the window itself.
GATES = 99


class DynamoFactStore(FactRecorder, WindowState, FactReader, PartProgress):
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
        # DynamoDB counts, because the function that closes a window has only a minute.
        captures = facts = 0
        for page in self._fact_pages(
            window_id,
            {":capture": {"S": "capture"}},
            FilterExpression="kind = :capture",
            Select="COUNT",
        ):
            captures += page["Count"]
            # Counted before the filter, so rows are in it too.
            facts += page["ScannedCount"]
        return captures, facts - captures

    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        return _by_kind(_items(self._fact_pages(window_id)))

    def load_part(self, part: Part) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        first, last = part.buckets
        # A filter: the rest of the window is read and paid for, but not received.
        pages = self._fact_pages(
            part.window_id,
            {":first": {"N": str(first)}, ":last": {"N": str(last)}},
            FilterExpression="ref_bucket BETWEEN :first AND :last",
        )
        return _by_kind(_items(pages))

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
        if not closed.agrees_with(event):
            raise FactConflict(
                f"window {event.window_id} is already closed with other counts or another date"
            )

    def mark_posted(self, part: Part) -> None:
        # The item is derived from the part alone, so writing again replaces like with like.
        self._client.put_item(TableName=self._table, Item=_from_part(part))

    def posted_parts(self, window_id: str) -> set[Part]:
        pages = self._pages(_window_partition(window_id), "PART#")
        return {_to_part(window_id, item) for item in _items(pages)}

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

    def _fact_pages(
        self, window_id: str, values: Item | None = None, **options: Any
    ) -> Iterator[QueryOutputTypeDef]:
        """Every page of the window's facts that the options let through, from every shard."""
        for shard in range(SHARDS):
            yield from self._pages(_partition(window_id, shard), "FACT#", values, **options)

    def _pages(
        self, partition: str, prefix: str, values: Item | None = None, **options: Any
    ) -> Iterable[QueryOutputTypeDef]:
        """Every page of the items of a partition whose sort key starts with the prefix."""
        return self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={
                ":pk": {"S": partition},
                ":prefix": {"S": prefix},
                **(values or {}),
            },
            ConsistentRead=True,
            **options,
        )


def _items(pages: Iterable[QueryOutputTypeDef]) -> Iterator[Item]:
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


def _window_partition(window_id: str) -> str:
    return f"WINDOW#{window_id}"


def _window_key(window_id: str) -> dict[str, Any]:
    return {"pk": {"S": _window_partition(window_id)}, "sk": {"S": "WINDOW"}}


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
        # What a part of a window is selected by. The name `bucket` is reserved in DynamoDB.
        "ref_bucket": {"N": str(bucket_of(fact.payment_ref))},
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


def _by_kind(items: Iterable[Item]) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
    captures: list[PaymentCaptured] = []
    rows: list[SettlementRow] = []
    for fact in map(_to_fact, items):
        if isinstance(fact, PaymentCaptured):
            captures.append(fact)
        else:
            rows.append(fact)
    return captures, rows


def _from_window(event: WindowClosed) -> Item:
    return {**_window_key(event.window_id), **_from_fields(event)}


def _to_window(item: Item) -> WindowClosed:
    return WindowClosed(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        expected_captures=int(item["expected_captures"]["N"]),
        expected_rows=int(item["expected_rows"]["N"]),
        window_date=date.fromisoformat(item["window_date"]["S"]),
    )


def _from_part(part: Part) -> Item:
    return {
        "pk": {"S": _window_partition(part.window_id)},
        "sk": {"S": f"PART#{part.count:05}#{part.index:05}"},
        "part_index": {"N": str(part.index)},
        "part_count": {"N": str(part.count)},
    }


def _to_part(window_id: str, item: Item) -> Part:
    return Part(window_id, int(item["part_index"]["N"]), int(item["part_count"]["N"]))


def _from_fields(event: Fact | WindowClosed) -> Item:
    """Event fields are all text, integers or dates. A date is stored as YYYY-MM-DD."""
    return {name: _attribute(value) for name, value in asdict(event).items()}


def _attribute(value: str | int | date) -> dict[str, str]:
    if isinstance(value, int):
        return {"N": str(value)}
    return {"S": value.isoformat() if isinstance(value, date) else value}
