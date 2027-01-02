"""The stores that one worker writes to, and a run of the worker, for the replay proofs."""

from collections.abc import Callable, Sequence
from typing import NamedTuple

from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import Event
from domain.models.message_codec import event_to_json
from domain.ports.calendar_port import CalendarPort
from domain.services.queue_draining_service import QueueDrainReport
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from tests.assembly import AnyFactStore, AnyLedger, build_queue_draining_service
from tests.fakes import (
    CalendarInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    Queue,
    digest_of,
)


class Books(NamedTuple):
    """A ledger, and the fact store and the calendar that stay with it for its whole life."""

    facts: AnyFactStore
    ledger: AnyLedger
    calendar: CalendarPort


type Run = Callable[[Books, Sequence[Event]], str]


def memory_books() -> Books:
    return Books(FactInMemoryAdapter(), LedgerInMemoryAdapter(), CalendarInMemoryAdapter())


def dynamo_books(client: DynamoDBClient, table: str) -> Books:
    return Books(
        FactDynamoDbAdapter(client, table),
        LedgerDynamoDbAdapter(client, table),
        CalendarDynamoDbAdapter(client, table),
    )


def deliver(books: Books, queue: Queue, events: Sequence[Event]) -> str:
    """Send the events through the worker and return the digest of the ledger."""
    queue.send(map(event_to_json, events))
    report = build_queue_draining_service(
        queue, books.facts, books.ledger, calendar=books.calendar
    ).drain_queue()
    assert report == QueueDrainReport(processed=len(events), dead_lettered=0, waiting=0)
    return digest_of(books.ledger)
