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
from settleguard.domain.matching import ReconException
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import Dataset, generate
from tests.conftest import temporary_table
from tests.fakes import InMemoryFactStore, InMemoryLedger, InMemoryQueue, digest_of, facts_of

DATA = generate(3, 60)
# Two windows with no payment in common: the references of the first are numbered below 61.
FIRST = generate(4, 30, window_id="w1")
SECOND = generate(5, 30, window_id="w2", first_ref=1000)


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


type Run = Callable[[Books, Sequence[Event]], str]


def shuffled(*windows: Dataset, seed: int) -> list[Event]:
    """Every event of the windows, some more than once, in an order chosen by the seed."""
    rng = random.Random(seed)
    events = [event for window in windows for event in window.events()]
    events += rng.choices(events, k=30)
    rng.shuffle(events)
    return events


def replay(books: Books, run: Run, *windows: Dataset, seed: int) -> set[str]:
    """Deliver a shuffle, then repeat facts and the closes. Returns the digest after each part."""
    digests = {run(books, shuffled(*windows, seed=seed))}
    # Every window has closed, so what follows reaches the worker after a successful close.
    for window in windows:
        assert books.facts.closed_window(window.close.window_id) == window.close
    facts = [fact for window in windows for fact in facts_of(window)]
    late = random.Random(seed).choices(facts, k=30)
    digests.add(run(books, [*late, *(window.close for window in windows)]))

    expected = frozenset[ReconException]().union(*(window.answer_key for window in windows))
    assert set(books.ledger.exceptions()) == expected
    return digests


def test_ten_shuffles_give_one_ledger(new_books: Callable[[], Books], run: Run) -> None:
    digests = set[str]()
    for seed in range(10):
        digests |= replay(new_books(), run, DATA, seed=seed)

    assert len(digests) == 1


def test_ten_replays_into_one_ledger_change_nothing(
    new_books: Callable[[], Books], run: Run
) -> None:
    books = new_books()
    digests = set[str]()
    for seed in range(10):
        digests |= replay(books, run, DATA, seed=seed)

    assert len(digests) == 1


def test_ten_shuffles_of_two_interleaved_windows_give_one_ledger(
    new_books: Callable[[], Books], run: Run
) -> None:
    digests = set[str]()
    for seed in range(10):
        digests |= replay(new_books(), run, FIRST, SECOND, seed=seed)

    assert len(digests) == 1


type _Payment = tuple[str, int, str, int]

# Few values, so that mismatches and repeated references are common.
_REFS = st.sampled_from([make_ref(number) for number in range(1, 6)])
_TERMS = (st.sampled_from([1000, 2000]), st.sampled_from(["USD", "EUR"]), st.sampled_from([30, 60]))
_PAYMENTS = st.tuples(_REFS, *_TERMS)
_NOISE: st.SearchStrategy[list[_Payment]] = st.one_of(
    st.just([]), st.just([]), st.lists(_PAYMENTS, max_size=3)
)


def _claims(payment: _Payment) -> st.SearchStrategy[_Payment]:
    """Mostly the correct claim about a payment, sometimes one with other terms."""
    correct = st.just(payment)
    return st.one_of(correct, correct, correct, st.tuples(st.just(payment[0]), *_TERMS))


@st.composite
def _deliveries(draw: st.DrawFn) -> tuple[list[Event], list[Event]]:
    """The events of one window in sorted order, and a reordering with repeats.

    Rows drawn on their own almost never match, so most are derived from a capture.
    """
    captures = draw(st.lists(_PAYMENTS, max_size=5, unique_by=lambda payment: payment[0]))
    captures += draw(_NOISE)
    rows = [
        draw(_claims(payment))
        for payment in captures
        for _ in range(draw(st.sampled_from([1, 1, 1, 0, 2])))
    ]
    rows += draw(_NOISE)
    events: list[Event] = [
        *(PaymentCaptured(f"c{i}", "w1", *fields) for i, fields in enumerate(captures)),
        *(
            SettlementRow(f"r{i}", "w1", ref, gross, fee, gross - fee, currency)
            for i, (ref, gross, currency, fee) in enumerate(rows)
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
