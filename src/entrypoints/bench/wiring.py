"""The adapters of a run: its two stores, on a table of their own in DynamoDB Local."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Protocol
from uuid import uuid4

from adapters.dynamodb.client import create_table, make_client
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from application.ports import (
    ExceptionWriter,
    FactReader,
    FactRecorder,
    JournalWriter,
    LedgerReader,
    PartProgress,
    WindowState,
)


class Facts(FactRecorder, WindowState, FactReader, PartProgress, Protocol):
    """Every role of the fact store, which one object plays."""


class Ledger(JournalWriter, ExceptionWriter, LedgerReader, Protocol):
    """Every role of the ledger, which one object plays."""


@contextmanager
def temporary_stores(on_new_entry: Callable[[], None]) -> Iterator[tuple[Facts, Ledger]]:
    """A fact store and a ledger on a new table, which is deleted however the run ends.

    `on_new_entry` is called once for each entry that is newly written.
    """
    client = make_client()
    table = f"bench-{uuid4().hex}"
    create_table(client, table)
    try:
        ledger = DynamoLedger(client, table, partial(_report_new, on_new_entry))
        yield DynamoFactStore(client, table), ledger
    finally:
        client.delete_table(TableName=table)


def _report_new(on_new_entry: Callable[[], None], point: str) -> None:
    if point == "after_post":
        on_new_entry()
