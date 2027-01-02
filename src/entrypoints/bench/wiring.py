"""The adapters of a run: its stores, on a table of their own in DynamoDB Local."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from typing import NamedTuple
from uuid import uuid4

from adapters.dynamodb.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from adapters.dynamodb.client.local import build_local_dynamodb_client
from adapters.dynamodb.fact_dynamodb_adapter import FactDynamoDbAdapter
from adapters.dynamodb.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from adapters.dynamodb.table import create_table


class BenchStores(NamedTuple):
    facts: FactDynamoDbAdapter
    ledger: LedgerDynamoDbAdapter
    calendar: CalendarDynamoDbAdapter


@contextmanager
def temporary_stores(
    on_new_entry: Callable[[], None], on_change: Callable[[], None] = lambda: None
) -> Iterator[BenchStores]:
    """The stores on a new table, which is deleted however the run ends.

    `on_new_entry` is called once for each entry that is newly written, and `on_change` once for
    each change of a card that posts no entry.
    """
    client = build_local_dynamodb_client()
    table = f"bench-{uuid4().hex}"
    create_table(client, table)
    try:
        hook = partial(_report_new, {"after_post": on_new_entry, "after_change": on_change})
        ledger_dynamodb_adapter = LedgerDynamoDbAdapter(client, table, hook)
        yield BenchStores(
            FactDynamoDbAdapter(client, table),
            ledger_dynamodb_adapter,
            CalendarDynamoDbAdapter(client, table),
        )
    finally:
        client.delete_table(TableName=table)


def _report_new(listeners: Mapping[str, Callable[[], None]], point: str) -> None:
    if point in listeners:
        listeners[point]()
