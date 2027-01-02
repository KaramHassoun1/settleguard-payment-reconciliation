"""A Lambda handler killed with SIGKILL in the middle of a late payment leaves nothing undone.

The worker takes windows and day messages in a fixed order, with the real handlers. The kill is
real, and everything that is checked after it is read from the table and the queue files. The five
moments of the design come first, each in a story of its own that ends with the message that was
interrupted, so that nothing but its second delivery can finish the work. Then come kills all over a
history.
"""

import json
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import date
from itertools import count, islice
from pathlib import Path
from typing import Literal

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import DayStartedEvent, Event, PaymentCapturedEvent, SettlementRow
from domain.models.message_codec import event_to_json
from domain.models.payment_card import WaitingStatus
from domain.models.payment_match import (
    ExceptionReason,
    ReconciliationException,
    build_missing_in_ledger_exception,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import calculate_section
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from synthetic.history import generate_history
from tests.comparing import answer_key_of, check_accounts, result_of
from tests.conftest import temporary_table
from tests.fakes import MessageQueueInMemoryAdapter, contents, window_of
from tests.proofs.books import deliver, memory_books
from tests.proofs.crash_lambda_worker import DEAD_LETTERS, EVENTS, PARTS
from tests.proofs.killing import kill_worker, run_worker, stored_messages

pytestmark = pytest.mark.db


def without_a_crash(events: Sequence[Event]) -> tuple[object, ...]:
    """What the ledger holds after the same events in the same order, from a worker in memory."""
    books = memory_books()
    deliver(books, MessageQueueInMemoryAdapter(), events)
    return contents(books.ledger)


class Crash:
    """One table and its queues, the worker that is killed on them and the one that finishes."""

    def __init__(
        self, client: DynamoDBClient, table: str, queues: Path, events: Sequence[Event]
    ) -> None:
        self.ledger = LedgerDynamoDbAdapter(client, table)
        self.calendar = CalendarDynamoDbAdapter(client, table)
        self._table = table
        self._queues = queues
        self._events = events
        with closing(MessageSqliteAdapter(queues / EVENTS)) as queue:
            queue.send(map(event_to_json, events))

    def kill(self, point: str, nth: int) -> None:
        kill_worker(self._arguments(point, nth))

    def finish_and_check(self) -> Counter[str]:
        """Start a worker that is left alone, and check that nothing was lost or done twice.

        Returns how often that worker passed each point.
        """
        worker = run_worker(self._arguments("none", 0))
        assert worker.returncode == 0, worker.stderr

        # Cards, the waiting list and closed exceptions too.
        assert contents(self.ledger) == without_a_crash(self._events)
        check_accounts(self.ledger)
        for name in (EVENTS, PARTS, DEAD_LETTERS):
            with closing(MessageSqliteAdapter(self._queues / name)) as queue:
                assert queue.pending() == 0, name
                assert queue.dead_letters() == [], name
        return Counter(json.loads(worker.stdout))

    def messages(self, name: str) -> Counter[str]:
        return stored_messages(self._queues / name)

    def _arguments(self, point: str, nth: int) -> list[object]:
        return ["-m", "tests.proofs.crash_lambda_worker", self._queues, self._table, point, nth]


type Start = Callable[[Sequence[Event]], Crash]


@pytest.fixture
def start(client: DynamoDBClient, table_name: str, tmp_path: Path) -> Start:
    return lambda events: Crash(client, table_name, tmp_path, events)


# The five moments

SALE = PaymentCapturedEvent("sale", "w1", make_ref(1), 1000, "USD", 30)
PAYOUT = SettlementRow("payout", "w2", SALE.payment_ref, 1000, 30, 970, "USD")
WRONG_PAYOUT = replace(PAYOUT, gross_minor=1100, net_minor=1070)
SALES = window_of("w1", date(2027, 1, 1), [SALE])
# The first day on which a sale of that window is overdue.
OVERDUE_DAY = DayStartedEvent(date(2027, 1, 8))


def payouts(row: SettlementRow) -> tuple[Event, ...]:
    return window_of(row.window_id, date(2027, 1, 3), [row])


def test_killed_after_noting_a_window_and_before_its_exceptions(start: Start) -> None:
    # The sale never comes, as it would close the exception whether or not it had been opened.
    crash = start(payouts(PAYOUT))

    crash.kill("after_change", 1)

    [card] = crash.ledger.list_payment_cards()
    assert card.capture is None
    assert card.noted_windows == {"w2"}
    assert crash.ledger.list_early_rows(SALE.payment_ref, "w2") == [PAYOUT]
    assert crash.ledger.list_open_exceptions() == []
    crash.finish_and_check()
    assert crash.ledger.list_open_exceptions() == [build_missing_in_ledger_exception(PAYOUT)]


def test_killed_after_a_capture_and_before_the_rows_noted_for_it(start: Start) -> None:
    crash = start([*payouts(PAYOUT), *SALES])

    crash.kill("after_post", 1)

    [card] = crash.ledger.list_payment_cards()
    assert card.capture == SALE
    assert card.noted_windows == {"w2"}
    assert [entry.kind for entry in crash.ledger.list_entries()] == ["capture"]
    assert crash.ledger.list_open_exceptions() == [build_missing_in_ledger_exception(PAYOUT)]
    crash.finish_and_check()
    assert crash.ledger.list_payment_statuses() == {SALE.payment_ref: "SETTLED"}
    assert crash.ledger.list_open_exceptions() == []


def test_killed_after_the_exception_for_a_wrong_row_and_before_the_card(start: Start) -> None:
    crash = start([*SALES, *payouts(WRONG_PAYOUT)])
    mismatch = ReconciliationException(
        "w2", ExceptionReason.AMOUNT_MISMATCH, (SALE.evidence, WRONG_PAYOUT.evidence)
    )

    crash.kill("before_change", 1)

    [card] = crash.ledger.list_payment_cards()
    assert crash.ledger.list_open_exceptions() == [mismatch]
    assert card.awaiting is WaitingStatus.WAITING
    assert crash.ledger.list_waiting_payments() == {(date(2027, 1, 1), SALE.payment_ref)}
    crash.finish_and_check()
    assert crash.ledger.list_open_exceptions() == [mismatch]
    assert crash.ledger.list_waiting_payments() == set()


def test_killed_in_the_middle_of_a_section(start: Start) -> None:
    in_one_section = (ref for ref in map(make_ref, count(1)) if calculate_section(ref) == 5)
    sales = [
        replace(SALE, event_id=f"sale {ref}", payment_ref=ref) for ref in islice(in_one_section, 4)
    ]
    crash = start([*window_of("w1", date(2027, 1, 1), sales), OVERDUE_DAY])

    crash.kill("after_change", 2)

    states = Counter(card.awaiting for card in crash.ledger.list_payment_cards())
    assert states == {WaitingStatus.OVERDUE: 2, WaitingStatus.WAITING: 2}
    assert (
        len(crash.ledger.list_open_exceptions()) == len(crash.ledger.list_waiting_payments()) == 2
    )
    # Five sections are done with, and ten have not begun.
    assert crash.messages(EVENTS) == Counter()
    assert crash.messages(PARTS) == {"in flight": 1, "waiting": 10}
    crash.finish_and_check()
    assert set(crash.ledger.list_open_exceptions()) == set(
        map(build_missing_in_settlement_exception, sales)
    )


def test_killed_after_storing_the_date_and_before_sending_the_sections(start: Start) -> None:
    crash = start([*SALES, OVERDUE_DAY])

    crash.kill("after_advance", 1)

    assert crash.calendar.find_latest_day() == OVERDUE_DAY.day
    assert crash.messages(EVENTS) == {"in flight": 1}
    assert crash.messages(PARTS) == Counter()
    assert crash.ledger.list_waiting_payments() == {(date(2027, 1, 1), SALE.payment_ref)}
    assert crash.ledger.list_open_exceptions() == []
    crash.finish_and_check()
    assert crash.ledger.list_open_exceptions() == [build_missing_in_settlement_exception(SALE)]


# Kills all over a history

HISTORY = generate_history(9, 30)
W1, W2, W3, W4, W5 = HISTORY.windows
DAYS = HISTORY.days
# From the fourth window back to the first, so that payouts come before their sales. The last day
# message flags the unpaid sales of the third. Those of the second and the first are flagged as they
# are posted, because a day has started by then that is late enough, and no message comes later that
# could do it. The payouts of the last window come for sales that are overdue and for sales that
# still wait. The last day of the history is left out: it flags nothing, so a kill at the message
# that would then be the last could not leave any work undone.
DELIVERIES = [*W4, *DAYS[:4], *W3, *DAYS[4:10], *W2, *W1, *W5]


@pytest.fixture(scope="module")
def calls(client: DynamoDBClient, tmp_path_factory: pytest.TempPathFactory) -> Counter[str]:
    """How often a worker that is never killed passes each point."""
    with temporary_table(client) as table:
        run = Crash(client, table, tmp_path_factory.mktemp("calls"), DELIVERIES)
        calls = run.finish_and_check()
        result = result_of(run.ledger, DELIVERIES)
        assert (result.statuses, result.waiting, result.exceptions) == answer_key_of(HISTORY)
        # Else the order would not have made anything open too early, and the kills show little.
        closed = {closing.exception.reason for closing in run.ledger.list_closed_exceptions()}
        assert closed == {ExceptionReason.MISSING_IN_SETTLEMENT, ExceptionReason.MISSING_IN_LEDGER}
    return calls


def call_reached(crash: Crash, point: str) -> int:
    """The number of the call that a worker was killed at, worked out from the table.

    Only for the first worker on a table, for which every write is new.
    """
    entries = crash.ledger.list_entries()
    if point == "after_post":
        return len(entries)
    if point == "after_change":
        # A card counts all of its changes, and those with an entry are posts.
        return sum(card.revision for card in crash.ledger.list_payment_cards()) - len(entries)
    if point == "after_advance":
        latest = crash.calendar.find_latest_day()
        assert latest is not None
        return DAYS.index(DayStartedEvent(latest)) + 1
    # A missing_in_settlement is written with its card, without a call of its own. A
    # missing_in_ledger that is closed had a call when it was opened and one when it was closed.
    opened = [e.reason for e in crash.ledger.list_open_exceptions()]
    closed = [closing.exception.reason for closing in crash.ledger.list_closed_exceptions()]
    written = len(opened) - opened.count(ExceptionReason.MISSING_IN_SETTLEMENT)
    return written + 2 * closed.count(ExceptionReason.MISSING_IN_LEDGER) + 1


@pytest.mark.parametrize(
    "point", ["after_change", "before_exception", "after_post", "after_advance"]
)
@pytest.mark.parametrize("nth", ["first", "middle", "last"])
def test_a_history_killed_and_delivered_again_gives_the_same_ledger(
    point: str, nth: Literal["first", "middle", "last"], start: Start, calls: Counter[str]
) -> None:
    crash = start(DELIVERIES)
    # Two thirds and not half, because that change is between two sales that a late window flags.
    call = {"first": 1, "middle": calls[point] * 2 // 3, "last": calls[point]}[nth]

    crash.kill(point, call)

    assert call_reached(crash, point) == call
    interrupted = EVENTS if point == "after_advance" else PARTS
    assert crash.messages(interrupted)["in flight"] == 1
    crash.finish_and_check()
