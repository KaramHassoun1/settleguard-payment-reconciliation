"""The same events, delivered in any order and any number of times, give the same ledger."""

import random
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing
from itertools import count
from pathlib import Path
from typing import NamedTuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.adapters.sqlite.queue import SqliteQueue
from settleguard.application.codec import to_json
from settleguard.application.ports import FactStore, Ledger, MessageQueue
from settleguard.application.worker import DrainReport, drain
from settleguard.domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import generate
from tests.conftest import temporary_table
from tests.fakes import InMemoryFactStore, InMemoryLedger, InMemoryQueue, digest_of

DATA = generate(3, 60)


class Books(NamedTuple):
    """A ledger and the fact store that stays with it for its whole life."""

    facts: FactStore
    ledger: Ledger


def memory_books() -> Books:
    return Books(InMemoryFactStore(), InMemoryLedger())


def dynamo_books(client: DynamoDBClient, table: str) -> Books:
    return Books(DynamoFactStore(client, table), DynamoLedger(client, table))


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def new_books(request: pytest.FixtureRequest) -> Iterator[Callable[[], Books]]:
    if request.param == "memory":
        yield memory_books
        return
    client: DynamoDBClient = request.getfixturevalue("client")
    with ExitStack() as tables:
        yield lambda: dynamo_books(client, tables.enter_context(temporary_table(client)))


def deliver(books: Books, queue: MessageQueue, events: Sequence[Event]) -> str:
    """Send the events through the worker and return the digest of the ledger."""
    queue.send(map(to_json, events))
    report = drain(queue, books.facts, books.ledger)
    assert report == DrainReport(processed=len(events), dead_lettered=0, waiting=0)
    return digest_of(books.ledger)


@pytest.fixture
def run(tmp_path: Path) -> Callable[[Books, Sequence[Event]], str]:
    """Deliver through a fresh durable queue."""
    numbers = count()

    def run(books: Books, events: Sequence[Event]) -> str:
        with closing(SqliteQueue(tmp_path / f"queue-{next(numbers)}.db")) as queue:
            return deliver(books, queue, events)

    return run


def redelivered(seed: int) -> list[Event]:
    """Every event of the data set, some more than once, in an order chosen by the seed."""
    rng = random.Random(seed)
    events = DATA.events() + rng.choices(DATA.events(), k=30)
    rng.shuffle(events)
    return events


def test_ten_shuffles_give_one_ledger(
    new_books: Callable[[], Books], run: Callable[[Books, Sequence[Event]], str]
) -> None:
    digests = set()
    for seed in range(10):
        books = new_books()
        digests.add(run(books, redelivered(seed)))
        assert set(books.ledger.exceptions()) == DATA.answer_key

    assert len(digests) == 1


def test_ten_replays_into_one_ledger_change_nothing(
    new_books: Callable[[], Books], run: Callable[[Books, Sequence[Event]], str]
) -> None:
    books = new_books()
    digests = set()
    for seed in range(10):
        digests.add(run(books, redelivered(seed)))
        assert set(books.ledger.exceptions()) == DATA.answer_key

    assert len(digests) == 1


# Few values, so that clean matches, mismatches and repeated references are all common.
_REFS = st.sampled_from([make_ref(number) for number in (1, 2, 3)])
_AMOUNTS = st.sampled_from([1000, 2000])
_FEES = st.sampled_from([30, 60])
_CURRENCIES = st.sampled_from(["USD", "EUR"])


@st.composite
def _deliveries(draw: st.DrawFn) -> tuple[list[Event], list[Event]]:
    """The events of one window in sorted order, and a reordering with repeats."""
    captures = draw(st.lists(st.tuples(_REFS, _AMOUNTS, _CURRENCIES, _FEES), max_size=8))
    rows = draw(st.lists(st.tuples(_REFS, _AMOUNTS, _FEES, _CURRENCIES), max_size=8))
    events: list[Event] = [
        *(PaymentCaptured(f"c{i}", "w1", *fields) for i, fields in enumerate(captures)),
        *(
            SettlementRow(f"r{i}", "w1", ref, gross, fee, gross - fee, currency)
            for i, (ref, gross, fee, currency) in enumerate(rows)
        ),
        WindowClosed("close", "w1", len(captures), len(rows)),
    ]
    repeats = draw(st.lists(st.sampled_from(events), max_size=8))
    return events, draw(st.permutations(events + repeats))


@settings(max_examples=300, deadline=None)
@given(_deliveries())
def test_any_order_gives_the_ledger_of_the_sorted_order(
    deliveries: tuple[list[Event], list[Event]],
) -> None:
    ordered, shuffled = deliveries

    expected = deliver(memory_books(), InMemoryQueue(), ordered)

    assert deliver(memory_books(), InMemoryQueue(), shuffled) == expected


@pytest.mark.db
@settings(max_examples=25, deadline=None)
@given(_deliveries())
def test_any_order_gives_the_ledger_of_the_sorted_order_on_dynamodb(
    client: DynamoDBClient, deliveries: tuple[list[Event], list[Event]]
) -> None:
    digests = []
    for events in deliveries:
        with temporary_table(client) as table:
            digests.append(deliver(dynamo_books(client, table), InMemoryQueue(), events))

    assert digests[0] == digests[1]
