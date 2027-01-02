"""The stores that one worker writes to, and a run of the worker, for the replay proofs."""

from collections.abc import Callable, Sequence
from typing import NamedTuple

from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.codec import to_json
from domain.models.events import Event
from domain.ports.calendar import Calendar
from domain.services.drain_queue import DrainReport
from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from tests.assembly import AnyFactStore, AnyLedger, drain_queue
from tests.fakes import InMemoryCalendar, InMemoryFactStore, InMemoryLedger, Queue, digest_of


class Books(NamedTuple):
    """A ledger, and the fact store and the calendar that stay with it for its whole life."""

    facts: AnyFactStore
    ledger: AnyLedger
    calendar: Calendar


type Run = Callable[[Books, Sequence[Event]], str]


def memory_books() -> Books:
    return Books(InMemoryFactStore(), InMemoryLedger(), InMemoryCalendar())


def dynamo_books(client: DynamoDBClient, table: str) -> Books:
    return Books(
        DynamoFactStore(client, table), DynamoLedger(client, table), DynamoCalendar(client, table)
    )


def deliver(books: Books, queue: Queue, events: Sequence[Event]) -> str:
    """Send the events through the worker and return the digest of the ledger."""
    queue.send(map(to_json, events))
    report = drain_queue(queue, books.facts, books.ledger, calendar=books.calendar)()
    assert report == DrainReport(processed=len(events), dead_lettered=0, waiting=0)
    return digest_of(books.ledger)
