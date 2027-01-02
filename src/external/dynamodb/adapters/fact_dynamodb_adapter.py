"""Facts and window state in DynamoDB.

Closing a window writes all of its gate items, and a fact is only written while its own gate is
absent. Both are transactions, so every fact is either in before the close or refused. Two
transactions that include the same gate at the same time conflict, even if both only check it, so
the facts of a window are spread over many gates.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import date
from typing import TYPE_CHECKING, Any

from domain.models.errors import FactConflictError
from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow, WindowClosedEvent
from domain.models.fact import Fact, FactAddResult
from domain.models.window_part import WindowPart, calculate_bucket
from domain.ports.fact_finder_port import FactFinderPort
from domain.ports.fact_reader_port import FactReaderPort
from domain.ports.fact_recorder_port import FactRecorderPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from domain.ports.window_state_port import WindowStatePort
from external.dynamodb.adapters.items import from_fields, to_capture, to_row
from external.dynamodb.client.batches import list_items_by_key
from external.dynamodb.client.transactions import Item, write_transaction

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import QueryOutputTypeDef, TransactWriteItemTypeDef

# Spreads the facts of one window over several partitions, so that none of them is hot.
SHARDS = 16

# The most that fit in the transaction that closes a window: 100 actions, one for the window itself.
GATES = 99


class FactDynamoDbAdapter(
    FactRecorderPort, WindowStatePort, FactReaderPort, FactFinderPort, WindowPartProgressPort
):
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

    def add_fact(self, fact: Fact) -> FactAddResult:
        # Looked up first, because closing a window needs all of its gates at once, and repeated
        # facts that kept checking them would hold it up.
        stored = self._get(_fact_key(fact.evidence))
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
        refusal = write_transaction(self._client, actions, self._sleep)
        if refusal is None:
            return FactAddResult.ADDED
        if refusal.action != 0:
            return FactAddResult.WINDOW_CLOSED
        return _check_repeat(refusal.stored, fact)

    def get_fact_counts(self, window_id: str) -> tuple[int, int]:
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

    def list_facts_for_window(
        self, window_id: str
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        return _by_kind(_items(self._fact_pages(window_id)))

    def list_facts_for_part(
        self, part: WindowPart
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        first, last = part.buckets
        # A filter: the rest of the window is read and paid for, but not received.
        pages = self._fact_pages(
            part.window_id,
            {":first": {"N": str(first)}, ":last": {"N": str(last)}},
            FilterExpression="ref_bucket BETWEEN :first AND :last",
        )
        return _by_kind(_items(pages))

    def list_facts_by_evidence(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        keys = [_fact_key(e) for e in evidence]
        items = list_items_by_key(self._client, self._table, keys, self._sleep)
        return {fact.evidence: fact for fact in map(_to_fact, items)}

    def find_window_closed_event(self, window_id: str) -> WindowClosedEvent | None:
        item = self._get(_window_key(window_id))
        return None if item is None else _to_window(item)

    def mark_window_closed(self, event: WindowClosedEvent) -> None:
        gates: list[TransactWriteItemTypeDef] = [
            {"Put": {"TableName": self._table, "Item": _gate_key(event.window_id, gate)}}
            for gate in range(GATES)
        ]
        actions = [self._put_if_absent(_from_window(event)), *gates]
        refusal = write_transaction(self._client, actions, self._sleep)
        if refusal is None:
            return
        closed = _to_window(refusal.stored)
        if not closed.agrees_with(event):
            raise FactConflictError(
                f"window {event.window_id} is already closed with other counts or another date"
            )

    def mark_part_posted(self, part: WindowPart) -> None:
        # The item is derived from the part alone, so writing again replaces like with like.
        self._client.put_item(TableName=self._table, Item=_from_part(part))

    def list_posted_parts(self, window_id: str) -> set[WindowPart]:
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


def _check_repeat(stored: Item, fact: Fact) -> FactAddResult:
    if _to_fact(stored) != fact:
        raise FactConflictError(f"{fact.event_id} is already recorded with other content")
    return FactAddResult.EXISTS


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


def _fact_key(evidence: Evidence) -> dict[str, Any]:
    return {
        "pk": {"S": _partition(evidence.window_id, _shard(evidence.event_id))},
        # The same key for both kinds, so that a capture and a row cannot share an event ID.
        "sk": {"S": f"FACT#{evidence.event_id}"},
    }


def _from_fact(fact: Fact) -> Item:
    return {
        **_fact_key(fact.evidence),
        "kind": {"S": "capture" if isinstance(fact, PaymentCapturedEvent) else "row"},
        # What a part of a window is selected by. The name `bucket` is reserved in DynamoDB.
        "ref_bucket": {"N": str(calculate_bucket(fact.payment_ref))},
        **from_fields(fact),
    }


def _to_fact(item: Item) -> Fact:
    return to_capture(item) if item["kind"]["S"] == "capture" else to_row(item)


def _by_kind(items: Iterable[Item]) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
    captures: list[PaymentCapturedEvent] = []
    rows: list[SettlementRow] = []
    for fact in map(_to_fact, items):
        if isinstance(fact, PaymentCapturedEvent):
            captures.append(fact)
        else:
            rows.append(fact)
    return captures, rows


def _from_window(event: WindowClosedEvent) -> Item:
    return {**_window_key(event.window_id), **from_fields(event)}


def _to_window(item: Item) -> WindowClosedEvent:
    return WindowClosedEvent(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        expected_captures=int(item["expected_captures"]["N"]),
        expected_rows=int(item["expected_rows"]["N"]),
        window_date=date.fromisoformat(item["window_date"]["S"]),
    )


def _from_part(part: WindowPart) -> Item:
    return {
        "pk": {"S": _window_partition(part.window_id)},
        "sk": {"S": f"PART#{part.count:05}#{part.index:05}"},
        "part_index": {"N": str(part.index)},
        "part_count": {"N": str(part.count)},
    }


def _to_part(window_id: str, item: Item) -> WindowPart:
    return WindowPart(window_id, int(item["part_index"]["N"]), int(item["part_count"]["N"]))
