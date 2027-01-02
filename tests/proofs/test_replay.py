"""The same events, delivered in any order and any number of times, give the same ledger."""

import random
from collections.abc import Callable

import pytest
from hypothesis import given, settings
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import Event
from domain.models.payment_match import ReconciliationException
from synthetic.generator import Dataset, generate
from tests.conftest import temporary_table
from tests.fakes import MessageQueueInMemoryAdapter, facts_of
from tests.proofs.books import Books, Run, deliver, dynamo_books, memory_books
from tests.strategies import deliveries

DATA = generate(3, 60)
# Two windows with no payment in common: the references of the first are numbered below 61.
FIRST = generate(4, 30, window_id="w1")
SECOND = generate(5, 30, window_id="w2", first_ref=1000)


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
        assert books.facts.find_window_closed_event(window.close.window_id) == window.close
    facts = [fact for window in windows for fact in facts_of(window)]
    late = random.Random(seed).choices(facts, k=30)
    digests.add(run(books, [*late, *(window.close for window in windows)]))

    expected = frozenset[ReconciliationException]().union(
        *(window.answer_key for window in windows)
    )
    assert set(books.ledger.list_open_exceptions()) == expected
    return digests


def digest_in_order(*windows: Dataset) -> str:
    """Of the ledger after every event once, window after window, from a worker in memory."""
    events = [event for window in windows for event in window.events()]
    return deliver(memory_books(), MessageQueueInMemoryAdapter(), events)


@pytest.mark.parametrize("seed", range(10))
def test_ten_shuffles_give_one_ledger(new_books: Callable[[], Books], run: Run, seed: int) -> None:
    """One case for each shuffle, which keeps the runs on DynamoDB short. All are compared with the
    ledger of one run in order, so together they show that the ten give one.
    """
    assert replay(new_books(), run, DATA, seed=seed) == {digest_in_order(DATA)}


def test_ten_replays_into_one_ledger_change_nothing(
    new_books: Callable[[], Books], run: Run
) -> None:
    books = new_books()
    digests = set[str]()
    for seed in range(10):
        digests |= replay(books, run, DATA, seed=seed)

    assert len(digests) == 1


@pytest.mark.parametrize("seed", range(10))
def test_ten_shuffles_of_two_interleaved_windows_give_one_ledger(
    new_books: Callable[[], Books], run: Run, seed: int
) -> None:
    """One case for each shuffle, as above."""
    digests = replay(new_books(), run, FIRST, SECOND, seed=seed)

    assert digests == {digest_in_order(FIRST, SECOND)}


@settings(max_examples=300, deadline=None)
@given(deliveries())
def test_any_order_gives_the_ledger_of_the_sorted_order(
    deliveries: tuple[list[Event], list[Event]],
) -> None:
    ordered, shuffled = deliveries

    expected = deliver(memory_books(), MessageQueueInMemoryAdapter(), ordered)

    assert deliver(memory_books(), MessageQueueInMemoryAdapter(), shuffled) == expected


@pytest.mark.db
@settings(max_examples=25, deadline=None)
@given(deliveries())
def test_any_order_gives_the_ledger_of_the_sorted_order_on_dynamodb(
    client: DynamoDBClient, deliveries: tuple[list[Event], list[Event]]
) -> None:
    digests = []
    for events in deliveries:
        with temporary_table(client) as table:
            digests.append(
                deliver(dynamo_books(client, table), MessageQueueInMemoryAdapter(), events)
            )

    assert digests[0] == digests[1]
