"""Several windows and the day messages, in any order and any number of times, give one result.

The result is compared with the answer key of the history, and with a model that does not know the
order.
"""

import random
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import date
from itertools import chain, permutations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import (
    DayStartedEvent,
    Event,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.fact import Fact
from domain.models.payment_match import ExceptionReason
from domain.models.payment_ref import make_ref
from domain.ports.ledger_reader_port import LedgerReaderPort
from synthetic.history import generate_history
from tests.assembly import build_day_start_service, build_fact_posting_service
from tests.comparing import answer_key_of, check_accounts, result_of
from tests.conftest import temporary_table
from tests.fakes import (
    CalendarInMemoryAdapter,
    LedgerInMemoryAdapter,
    MessageQueueInMemoryAdapter,
    contents,
    window_of,
)
from tests.model import expected_result
from tests.overtaking import Action, runs_overtaken
from tests.proofs.books import Books, Run, deliver, dynamo_books, memory_books
from tests.strategies import Step, history_deliveries

HISTORY = generate_history(9, 30)
REPEATS = 30

# The two exceptions that the system closes by itself. A run closes one only if something came in an
# order that made it open too early.
CLOSED_BY_THE_SYSTEM = {ExceptionReason.MISSING_IN_SETTLEMENT, ExceptionReason.MISSING_IN_LEDGER}


def shuffled(seed: int, repeats: int = REPEATS) -> list[Event]:
    """Every event of the history, and some of them again, in an order chosen by the seed.

    The facts of each window are spread over a stretch of their own, among those of other windows
    and the days. In an even shuffle, every window would be complete only near the end, after
    nearly all the days.
    """
    rng = random.Random(seed)
    places: list[tuple[float, Event]] = []
    for *facts, close in HISTORY.windows:
        start = rng.random()
        places += [(start + rng.random(), fact) for fact in facts]
        # Some close events come too early and have to wait.
        places.append((start + rng.choice([1, 1, rng.random()]), close))
    others = [*HISTORY.days, *rng.choices(HISTORY.events(), k=repeats)]
    places += [(2 * rng.random(), event) for event in others]
    return [event for _, event in sorted(places, key=lambda place: place[0])]


def check(ledger: LedgerReaderPort, events: Sequence[Event]) -> None:
    check_accounts(ledger)
    assert result_of(ledger, events) == expected_result(events)


def check_history(ledger: LedgerReaderPort) -> set[ExceptionReason]:
    """Returns the reasons of the closed exceptions, which are not part of the result."""
    check(ledger, HISTORY.events())
    result = result_of(ledger, HISTORY.events())
    assert (result.statuses, result.waiting, result.exceptions) == answer_key_of(HISTORY)
    return {closing.exception.reason for closing in ledger.list_closed_exceptions()}


@pytest.mark.parametrize("seed", range(10))
def test_ten_shuffles_of_a_history_give_one_result(
    new_books: Callable[[], Books], run: Run, seed: int
) -> None:
    """One case for each shuffle, which keeps the runs on DynamoDB short. All are compared with the
    same answer key, so together they show that the ten give one result.
    """
    books = new_books()
    run(books, shuffled(seed))

    # Else the order would not have made anything open too early, and the case would show little.
    assert check_history(books.ledger) == CLOSED_BY_THE_SYSTEM


def test_ten_replays_of_a_history_change_nothing(new_books: Callable[[], Books], run: Run) -> None:
    """All into one ledger. Every event of a replay is a repeat, so none comes twice within it."""
    books = new_books()
    digest = run(books, shuffled(0))
    before = contents(books.ledger)
    assert check_history(books.ledger) == CLOSED_BY_THE_SYSTEM

    for seed in range(1, 11):
        assert run(books, shuffled(seed, repeats=0)) == digest
        # Cards, the waiting list and closed exceptions too.
        assert contents(books.ledger) == before


def test_every_order_of_the_windows_gives_one_result() -> None:
    closed = set[ExceptionReason]()
    for seed, windows in enumerate(permutations(HISTORY.windows)):
        rng = random.Random(seed)
        # Each day comes before one of the windows or after the last, once, so that no repeat makes
        # up for what the order broke.
        steps: list[list[Step]] = [[window] for window in windows] + [[]]
        for day in HISTORY.days:
            rng.choice(steps).insert(0, (day,))
        books = memory_books()
        deliver(books, MessageQueueInMemoryAdapter(), list(chain(*chain(*steps))))
        closed |= check_history(books.ledger)

    assert closed == CLOSED_BY_THE_SYSTEM


# Two cases for each test with Hypothesis, which keeps those on DynamoDB short. They differ in the
# kind of order and not only in a number, because Hypothesis can draw the same examples for every
# case of a test, and does so by default on CI.
both_kinds_of_order = pytest.mark.parametrize(
    "mixed", [False, True], ids=["one-after-the-other", "mixed"]
)


@both_kinds_of_order
@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_any_history_in_any_order_agrees_with_the_model(mixed: bool, data: st.DataObject) -> None:
    events = data.draw(history_deliveries(mixed=mixed))
    books = memory_books()
    deliver(books, MessageQueueInMemoryAdapter(), events)
    check(books.ledger, events)


@pytest.mark.db
@both_kinds_of_order
@settings(max_examples=13, deadline=None)
@given(data=st.data())
def test_any_history_in_any_order_agrees_with_the_model_on_dynamodb(
    client: DynamoDBClient, mixed: bool, data: st.DataObject
) -> None:
    """Both cases together have 26 examples."""
    events = data.draw(history_deliveries(mixed=mixed))
    with temporary_table(client) as table:
        books = dynamo_books(client, table)
        deliver(books, MessageQueueInMemoryAdapter(), events)
        check(books.ledger, events)


def check_two_captures(books: Books, events: Sequence[Event]) -> None:
    """Which capture is posted depends on the order, so nothing is claimed about the amounts."""
    check_accounts(books.ledger)
    # Every window is posted: each of its events is in an entry, or in an exception that is open.
    posted = chain.from_iterable(entry.evidence for entry in books.ledger.list_entries())
    reported = chain.from_iterable(e.evidence for e in books.ledger.list_open_exceptions())
    facts = [e for e in events if isinstance(e, PaymentCapturedEvent | SettlementRow)]
    assert {*posted, *reported} == {fact.evidence for fact in facts}
    # A row of a payment that has a status has its capture, so it is not unknown any more.
    statuses = books.ledger.list_payment_statuses()
    of_captured = {
        fact.evidence
        for fact in facts
        if isinstance(fact, SettlementRow) and fact.payment_ref in statuses
    }
    unknown = [
        e
        for e in books.ledger.list_open_exceptions()
        if e.reason is ExceptionReason.MISSING_IN_LEDGER
    ]
    assert of_captured.isdisjoint(chain.from_iterable(e.evidence for e in unknown))


@both_kinds_of_order
@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_a_reference_captured_in_two_windows_never_posts_twice(
    mixed: bool, data: st.DataObject
) -> None:
    events = data.draw(history_deliveries(mixed=mixed, captured_in_two=True))
    books = memory_books()
    deliver(books, MessageQueueInMemoryAdapter(), events)
    check_two_captures(books, events)


@pytest.mark.db
@both_kinds_of_order
@settings(max_examples=13, deadline=None)
@given(data=st.data())
def test_a_reference_captured_in_two_windows_never_posts_twice_on_dynamodb(
    client: DynamoDBClient, mixed: bool, data: st.DataObject
) -> None:
    """Both cases together have 26 examples."""
    events = data.draw(history_deliveries(mixed=mixed, captured_in_two=True))
    with temporary_table(client) as table:
        books = dynamo_books(client, table)
        deliver(books, MessageQueueInMemoryAdapter(), events)
        check_two_captures(books, events)


def action_of(step: Step) -> Action:
    """Posts the window or starts the day, on one thread so that its calls have a fixed order."""
    captures = [event for event in step if isinstance(event, PaymentCapturedEvent)]
    rows = [event for event in step if isinstance(event, SettlementRow)]

    def act(ledger: LedgerInMemoryAdapter, calendar: CalendarInMemoryAdapter) -> None:
        match step[-1]:
            case WindowClosedEvent(window_date=window_date):
                build_fact_posting_service(ledger, workers=1, calendar=calendar).post_facts(
                    captures, rows, window_date
                )
            case DayStartedEvent() as day:
                build_day_start_service(ledger, calendar, workers=1).start_day(day)

    return act


SALE = PaymentCapturedEvent("sale", "w1", make_ref(1), 1000, "USD", 30)
RIGHT = SettlementRow("right", "w1", SALE.payment_ref, 1000, 30, 970, "USD")
WRONG = replace(RIGHT, event_id="wrong", gross_minor=1100, net_minor=1070)
AGAIN = replace(RIGHT, event_id="again")


def ledgers_of_two_workers(steps: Sequence[Step]) -> Iterator[LedgerInMemoryAdapter]:
    """One for every order of the steps, every step that a second worker can overtake, and every
    point at which it can do so.
    """
    for order in permutations(map(action_of, steps)):
        for at, busy in enumerate(order):
            earlier, later = order[:at], order[at + 1 :]
            yield from runs_overtaken(earlier, busy, busy, later)
            if later:
                yield from runs_overtaken(earlier, busy, later[0], later[1:])


def rows_in(window: str, *choices: list[SettlementRow]) -> pytest.MarkDecorator:
    names = [" and ".join(row.event_id for row in rows) or "nothing" for rows in choices]
    return pytest.mark.parametrize(window, choices, ids=names)


@rows_in("third", [], [RIGHT], [WRONG])
@rows_in("second", [], [RIGHT], [WRONG], [RIGHT, AGAIN], [RIGHT, WRONG])
@rows_in("first", [], [RIGHT], [WRONG])
def test_two_workers_at_once_on_one_payment_agree_with_the_model(
    first: list[SettlementRow], second: list[SettlementRow], third: list[SettlementRow]
) -> None:
    """The windows of a payment and the day on which it is overdue, in every order. While one worker
    is busy with a step, another does the next one, or the same one again, from start to end. It
    does so between any two calls of the first to a store.
    """
    steps = [
        window_of("w1", date(2027, 1, 1), [SALE, *first]),
        (DayStartedEvent(date(2027, 1, 8)),),
    ]
    for window_id, rows in (("w2", second), ("w3", third)):
        if rows:
            facts = [replace(row, window_id=window_id) for row in rows]
            steps.append(window_of(window_id, date(2027, 1, 3), facts))
    events = list(chain(*steps))

    for ledger in ledgers_of_two_workers(steps):
        check(ledger, events)


@rows_in("third", [], [RIGHT])
@rows_in("second", [], [RIGHT], [WRONG])
@rows_in("first", [], [RIGHT], [WRONG])
def test_two_workers_at_once_on_a_payment_captured_twice_never_post_twice(
    first: list[SettlementRow], second: list[SettlementRow], third: list[SettlementRow]
) -> None:
    """As above, with a second window that captures the reference again, for another amount. Which
    capture is posted depends on the order, so only the accounts are checked.
    """
    # The amount of the wrong row, which is therefore right for this capture.
    again = replace(SALE, event_id="sale again", window_id="w2", amount_minor=1100)
    steps = [
        window_of("w1", date(2027, 1, 1), [SALE, *first]),
        (DayStartedEvent(date(2027, 1, 8)),),
    ]
    facts: list[Fact] = [again, *(replace(row, window_id="w2") for row in second)]
    steps.append(window_of("w2", date(2027, 1, 3), facts))
    if third:
        of_third = [replace(row, window_id="w3") for row in third]
        steps.append(window_of("w3", date(2027, 1, 3), of_third))

    for ledger in ledgers_of_two_workers(steps):
        check_accounts(ledger)
