"""The adapters of a run: its stores, on a table of their own in DynamoDB Local."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from typing import NamedTuple
from uuid import uuid4

from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from external.dynamodb.adapters.table import create_table
from external.dynamodb.client.local import make_client


class Stores(NamedTuple):
    facts: DynamoFactStore
    ledger: DynamoLedger
    calendar: DynamoCalendar


@contextmanager
def temporary_stores(
    on_new_entry: Callable[[], None], on_change: Callable[[], None] = lambda: None
) -> Iterator[Stores]:
    """The stores on a new table, which is deleted however the run ends.

    `on_new_entry` is called once for each entry that is newly written, and `on_change` once for
    each change of a card that posts no entry.
    """
    client = make_client()
    table = f"bench-{uuid4().hex}"
    create_table(client, table)
    try:
        hook = partial(_report_new, {"after_post": on_new_entry, "after_change": on_change})
        ledger = DynamoLedger(client, table, hook)
        yield Stores(DynamoFactStore(client, table), ledger, DynamoCalendar(client, table))
    finally:
        client.delete_table(TableName=table)


def _report_new(listeners: Mapping[str, Callable[[], None]], point: str) -> None:
    if point in listeners:
        listeners[point]()
