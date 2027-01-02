"""A history tells every story, and its answer key agrees with the model."""

import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from typing import NamedTuple

import pytest

from domain.models.events import (
    DayStartedEvent,
    Evidence,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.journal_entry import build_capture_entry, build_settlement_entry
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import is_valid_ref, make_ref
from synthetic.history import History, generate_history, late_windows
from tests.comparing import answer_key_of
from tests.model import expected_result, interchangeable_rows

START = date(2027, 1, 1)
SEEDS = range(20)


class Told(NamedTuple):
    """What a history tells about one payment. Days are counted from its start."""

    captured: int | None
    paid: list[tuple[int, bool]]  # the day of each row, and whether it is as it should be
    status: str | None
    waits: bool
    overdue: bool


# The stories under "Test data" in the design. The windows are 0, 1, 2, 5 and 10 days after the
# start. What the garbled references hide looks here like a payment that is never paid.
STORIES: dict[str, Callable[[Told], bool]] = {
    "paid in its own window": lambda p: p.paid == [(p.captured, True)],
    "paid in a later window": lambda p: (
        len(p.paid) == 1 and p.paid[0][1] and 1 <= days_until_paid(p) <= 7
    ),
    "paid after more than 7 days": lambda p: (
        len(p.paid) == 1 and p.paid[0][1] and days_until_paid(p) > 7
    ),
    "never paid and overdue": lambda p: not p.paid and p.overdue,
    "never paid and still waiting": lambda p: not p.paid and p.waits,
    "paid wrongly in its own window": lambda p: p.paid == [(p.captured, False)],
    "paid wrongly in a later window": lambda p: (
        len(p.paid) == 1 and not p.paid[0][1] and days_until_paid(p) > 0
    ),
    "paid wrongly and then correctly": lambda p: (
        [right for _, right in p.paid] == [False, True] and p.paid[0][0] < p.paid[1][0]
    ),
    "paid twice in different windows": lambda p: (
        [right for _, right in p.paid] == [True, True] and p.paid[0][0] < p.paid[1][0]
    ),
    "paid twice in its own window": lambda p: p.paid == [(p.captured, True)] * 2,
    "never captured": lambda p: p.captured is None and len(p.paid) == 1,
}


def days_until_paid(payment: Told) -> int:
    """0 for a row without a capture, which is no late payment."""
    return 0 if payment.captured is None else payment.paid[0][0] - payment.captured


def payments_of(history: History) -> dict[str, Told]:
    captures: dict[str, tuple[int, PaymentCapturedEvent]] = {}
    rows: dict[str, list[tuple[int, SettlementRow]]] = {}
    for window in history.windows:
        *facts, close = window
        assert isinstance(close, WindowClosedEvent)
        day = (close.window_date - START).days
        for fact in facts:
            if isinstance(fact, PaymentCapturedEvent):
                assert fact.payment_ref not in captures
                captures[fact.payment_ref] = (day, fact)
            elif isinstance(fact, SettlementRow) and is_valid_ref(fact.payment_ref):
                rows.setdefault(fact.payment_ref, []).append((day, fact))

    overdue = {
        evidence
        for e in history.exceptions
        if e.reason is ExceptionReason.MISSING_IN_SETTLEMENT
        for evidence in e.evidence
    }

    def tell(ref: str) -> Told:
        captured, capture = captures.get(ref, (None, None))
        return Told(
            captured,
            [(day, is_right(capture, row)) for day, row in rows.get(ref, [])],
            history.statuses.get(ref),
            ref in history.waiting,
            capture is not None and capture.evidence in overdue,
        )

    return {ref: tell(ref) for ref in captures.keys() | rows.keys()}


def is_right(capture: PaymentCapturedEvent | None, row: SettlementRow) -> bool:
    if capture is None:
        return False
    amount, fee = capture.amount_minor, capture.expected_fee_minor
    claimed = (row.gross_minor, row.fee_minor, row.net_minor, row.currency)
    return claimed == (amount, fee, amount - fee, capture.currency)


def test_same_seed_same_history() -> None:
    assert generate_history(7, 100) == generate_history(7, 100)
    assert generate_history(7, 100) != generate_history(8, 100)


def test_same_seed_same_history_in_another_process() -> None:
    # String hashing differs between processes, so iterating a set would show up here.
    script = (
        "from synthetic.history import generate_history; print(generate_history(7, 100).events())"
    )
    outputs = {
        subprocess.check_output(
            [sys.executable, "-c", script], env={**os.environ, "PYTHONHASHSEED": hash_seed}
        )
        for hash_seed in ("1", "2", "3")
    }

    assert len(outputs) == 1


@pytest.mark.parametrize("seed", SEEDS)
def test_the_smallest_history_tells_every_story(seed: int) -> None:
    history = generate_history(seed, 30)

    payments = payments_of(history)
    counts = Counter(
        name for payment in payments.values() for name, tells in STORIES.items() if tells(payment)
    )

    assert set(counts) == set(STORIES)
    # Each payment tells one story, and none tells another than these.
    assert counts.total() == len(payments) == 30
    reasons = Counter(e.reason for e in history.exceptions)
    # Two captures of one payment are left out, because their result can depend on the order.
    assert set(reasons) == set(ExceptionReason) - {ExceptionReason.DUPLICATE_CAPTURE}
    assert len(history.paid_twice) == counts["paid twice in different windows"]


@pytest.mark.parametrize("seed", SEEDS)
def test_a_garbled_row_can_hide_the_payout_of_an_overdue_and_of_a_waiting_payment(
    seed: int,
) -> None:
    history = generate_history(seed, 30)
    garbled = [
        event
        for event in history.events()
        if isinstance(event, SettlementRow) and not is_valid_ref(event.payment_ref)
    ]
    unpaid = [told for told in payments_of(history).values() if not told.paid]

    # At least one of each kind is behind a garbled row, and one is not.
    assert len(garbled) >= 2
    assert sum(told.overdue for told in unpaid) >= 2
    assert sum(told.waits for told in unpaid) >= 2


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("payments", [30, 200])
def test_the_answer_key_agrees_with_the_model(seed: int, payments: int) -> None:
    history = generate_history(seed, payments)
    expected = expected_result(history.events())

    assert answer_key_of(history) == (expected.statuses, expected.waiting, expected.exceptions)
    assert interchangeable_rows(history.events()) == history.paid_twice


def test_five_windows_and_eleven_days() -> None:
    history = generate_history(1, 50, start=date(2027, 3, 1))

    closes = [window[-1] for window in history.windows]
    dates = [close.window_date for close in closes if isinstance(close, WindowClosedEvent)]
    assert dates == [date(2027, 3, day) for day in (1, 2, 3, 6, 11)]
    assert history.days == tuple(
        DayStartedEvent(date(2027, 3, 1) + timedelta(days=days)) for days in range(11)
    )
    in_windows = [event for window in history.windows for event in window]
    assert history.events() == [*in_windows, *history.days]


def test_each_window_ends_with_its_close_event_which_counts_its_facts() -> None:
    history = generate_history(1, 50)

    names = set[Evidence]()
    for window in history.windows:
        *facts, close = window
        assert isinstance(close, WindowClosedEvent)
        captures = [fact for fact in facts if isinstance(fact, PaymentCapturedEvent)]
        rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
        assert close.expected_counts == (len(captures), len(rows))
        assert len(captures) + len(rows) == len(facts)
        evidence = [*(c.evidence for c in captures), *(r.evidence for r in rows)]
        assert {e.window_id for e in evidence} == {close.window_id}
        names.update(evidence)
    # No two events share a window and an ID.
    assert len(names) == sum(len(window) - 1 for window in history.windows)


def test_the_references_are_numbered_from_one() -> None:
    history = generate_history(1, 50)
    assert set(payments_of(history)) == {make_ref(number) for number in range(1, 51)}


def test_fewer_than_30_payments_are_rejected() -> None:
    with pytest.raises(ValueError, match="at least 30"):
        generate_history(1, 29)


def test_late_windows_pay_the_first_sales_and_never_the_last() -> None:
    windows = late_windows(seed=1, payments=40, first_ref=100)

    captures = [e for e in windows.sales.facts if isinstance(e, PaymentCapturedEvent)]
    rows = [e for e in windows.payouts.facts if isinstance(e, SettlementRow)]
    unpaid = [e for e in windows.unpaid.facts if isinstance(e, PaymentCapturedEvent)]
    assert (len(captures), len(rows), len(unpaid)) == (40, 40, 40)
    assert (len(windows.sales.facts), len(windows.payouts.facts)) == (40, 40)
    refs = {capture.payment_ref for capture in captures}
    assert refs == {row.payment_ref for row in rows}
    # What each story should leave in the ledger, built from the sales and the rows that pay them.
    by_ref = {row.payment_ref: row for row in rows}
    matches = [PaymentMatch(capture, by_ref[capture.payment_ref]) for capture in captures]
    assert sorted(windows.paid_entries(), key=lambda e: e.entry_id) == sorted(
        [*map(build_capture_entry, captures), *map(build_settlement_entry, matches)],
        key=lambda e: e.entry_id,
    )
    assert sorted(windows.unpaid_entries(), key=lambda e: e.entry_id) == sorted(
        map(build_capture_entry, unpaid), key=lambda e: e.entry_id
    )
    assert refs == {make_ref(number) for number in range(100, 140)}
    assert {c.payment_ref for c in unpaid} == {make_ref(number) for number in range(140, 180)}
    assert [(w.close.expected_captures, w.close.expected_rows) for w in windows.each()] == [
        (40, 0),
        (0, 40),
        (40, 0),
    ]
    assert {e.window_id for w in windows.each() for e in w.facts} == {
        w.close.window_id for w in windows.each()
    }
    assert windows.flagged == frozenset(map(build_missing_in_settlement_exception, unpaid))
    # The day on which the payments that are never paid have waited for the 7 days they may.
    assert windows.day.day == windows.unpaid.close.window_date + timedelta(days=7)
    assert windows == late_windows(seed=1, payments=40, first_ref=100)


def test_too_few_late_payments_are_refused() -> None:
    with pytest.raises(ValueError, match="payments"):
        late_windows(seed=1, payments=19, first_ref=1)
