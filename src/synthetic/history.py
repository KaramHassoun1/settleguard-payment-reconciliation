"""Seeded histories: several windows on different days and the day messages, with an answer key.

The answer key comes from the story chosen for each payment, never from the matcher, so the two can
be checked against each other. A history tells every story, and the late windows only two, with any
number of payments each.
"""

import random
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum, auto
from itertools import chain, combinations, product

from domain.models.events import (
    DayStartedEvent,
    Event,
    Evidence,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.journal_entry import JournalEntry, build_capture_entry, build_settlement_entry
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from synthetic.generator import MIN_ROWS, Scenario, exceptions_for, make_capture, make_rows

MIN_PAYMENTS = 30

# Days after the start on which the windows are dated. A day message comes for each day to the last.
_WINDOW_DAYS = (0, 1, 2, 5, 10)
_LAST_DAY = 10
# A payment may wait for 7 days. By the last day, those without a payout in the first three windows
# have waited for longer, and those in the last two have not.
_WAITING_DAYS = 7
_LONG_AGO, _RECENT = (0, 1, 2), (3, 4)


class _End(Enum):
    """What has become of a payment by the end of the history."""

    SETTLED = auto()
    PAID_WRONGLY = auto()
    OVERDUE = auto()
    WAITING = auto()
    NEVER_CAPTURED = auto()


@dataclass(frozen=True, slots=True)
class _Story:
    # The window of the capture, then that of each payout, by number. One of these is chosen.
    windows: Sequence[tuple[int, ...]]
    # The problem of each payout. None is a correct one.
    payouts: tuple[Scenario, ...]
    end: _End


_WINDOWS = range(len(_WINDOW_DAYS))
_OWN = [(window, window) for window in _WINDOWS]
_LATER = list(combinations(_WINDOWS, 2))
_IN_TIME = [(a, b) for a, b in _LATER if _WINDOW_DAYS[b] - _WINDOW_DAYS[a] <= _WAITING_DAYS]
_TOO_LATE = [pair for pair in _LATER if pair not in _IN_TIME]
# The first payout may come in the window of the sale, the second in a later one.
_IN_TWO_WINDOWS = [(a, b, c) for a, b, c in product(_WINDOWS, repeat=3) if a <= b < c]

_MISMATCHES = (
    ExceptionReason.CURRENCY_MISMATCH,
    ExceptionReason.AMOUNT_MISMATCH,
    ExceptionReason.FEE_MISMATCH,
)

_STORIES = (
    # Paid in its own window, in a later one, or after more than 7 days.
    _Story(_OWN, (None,), _End.SETTLED),
    _Story(_IN_TIME, (None,), _End.SETTLED),
    _Story(_TOO_LATE, (None,), _End.SETTLED),
    # Never paid.
    _Story([(window,) for window in _LONG_AGO], (), _End.OVERDUE),
    _Story([(window,) for window in _RECENT], (), _End.WAITING),
    # Paid wrongly in its own window or a later one, and wrongly and then correctly.
    *(_Story(_OWN, (problem,), _End.PAID_WRONGLY) for problem in _MISMATCHES),
    *(_Story(_LATER, (problem,), _End.PAID_WRONGLY) for problem in _MISMATCHES),
    *(_Story(_IN_TWO_WINDOWS, (problem, None), _End.SETTLED) for problem in _MISMATCHES),
    # Paid twice, in one window and in two.
    _Story(_OWN, (ExceptionReason.DUPLICATE_ROW,), _End.SETTLED),
    _Story(_IN_TWO_WINDOWS, (None, None), _End.SETTLED),
    # A row whose capture never comes. The first window is that of the capture there would be.
    _Story(_OWN, (ExceptionReason.MISSING_IN_LEDGER,), _End.NEVER_CAPTURED),
    # A garbled reference, so nothing tells that the payment was paid.
    _Story(
        [(a, b) for a, b in _OWN + _LATER if a in _LONG_AGO],
        (ExceptionReason.GARBLED_REFERENCE,),
        _End.OVERDUE,
    ),
    _Story(
        [(a, b) for a, b in _OWN + _LATER if a in _RECENT],
        (ExceptionReason.GARBLED_REFERENCE,),
        _End.WAITING,
    ),
)


@dataclass(frozen=True, slots=True)
class History:
    windows: tuple[tuple[Event, ...], ...]  # every event of each window, its close event last
    days: tuple[DayStartedEvent, ...]
    statuses: Mapping[str, str]
    waiting: frozenset[str]  # references that still wait after the last day
    exceptions: frozenset[ReconciliationException]  # open at the end, without those for paid_twice
    # The correct rows of each payment that is paid in two windows. The first one processed settles
    # it, and the other is a duplicate_row, so what they are named in depends on the order.
    paid_twice: Mapping[str, frozenset[Evidence]]

    def events(self) -> list[Event]:
        return [*chain.from_iterable(self.windows), *self.days]


def generate_history(seed: int, payments: int, start: date = date(2027, 1, 1)) -> History:
    """Build five windows and a message for each of eleven days, with every story at least once.

    References are numbered from 1 to `payments`. None is captured twice, because the result would
    depend on the order.
    """
    if payments < MIN_PAYMENTS:
        raise ValueError(f"payments must be at least {MIN_PAYMENTS}: {payments}")
    rng = random.Random(seed)
    stories = [*_STORIES, *rng.choices(_STORIES, k=payments - len(_STORIES))]
    # So that a reference does not tell its story.
    rng.shuffle(stories)

    captures: list[list[PaymentCapturedEvent]] = [[] for _ in _WINDOWS]
    rows: list[list[SettlementRow]] = [[] for _ in _WINDOWS]
    statuses: dict[str, str] = {}
    waiting: set[str] = set()
    exceptions: list[ReconciliationException] = []
    paid_twice: dict[str, frozenset[Evidence]] = {}

    for number, story in enumerate(stories, start=1):
        captured_in, *paid_in = rng.choice(story.windows)
        capture = make_capture(rng, _window_id(captured_in), make_ref(number))
        ref = capture.payment_ref
        if story.end is not _End.NEVER_CAPTURED:
            captures[captured_in].append(capture)
            statuses[ref] = "SETTLED" if story.end is _End.SETTLED else "CAPTURED"
        if story.end is _End.WAITING:
            waiting.add(ref)
        if story.end is _End.OVERDUE:
            evidence = (capture.evidence,)
            exceptions.append(
                ReconciliationException(
                    capture.window_id, ExceptionReason.MISSING_IN_SETTLEMENT, evidence
                )
            )

        correct: list[Evidence] = []
        for window, problem in zip(paid_in, story.payouts, strict=True):
            claimed = make_rows(rng, capture, _window_id(window), problem)
            rows[window].extend(claimed)
            exceptions.extend(exceptions_for(problem, capture, claimed))
            if problem is None:
                correct.extend(row.evidence for row in claimed)
        if len(correct) > 1:
            paid_twice[ref] = frozenset(correct)

    windows = tuple(
        _window(rng, _window_id(window), start + timedelta(days), captures[window], rows[window])
        for window, days in enumerate(_WINDOW_DAYS)
    )
    return History(
        windows,
        tuple(DayStartedEvent(start + timedelta(days)) for days in range(_LAST_DAY + 1)),
        statuses,
        frozenset(waiting),
        frozenset(exceptions),
        paid_twice,
    )


def _window_id(window: int) -> str:
    return f"w{window + 1}"


def _window(
    rng: random.Random,
    window_id: str,
    window_date: date,
    captures: Sequence[PaymentCapturedEvent],
    rows: Sequence[SettlementRow],
) -> tuple[Event, ...]:
    facts: list[PaymentCapturedEvent | SettlementRow] = [*captures, *rows]
    rng.shuffle(facts)
    close = WindowClosedEvent(
        f"{window_id}-close", window_id, len(captures), len(rows), window_date
    )
    return (*facts, close)


@dataclass(frozen=True, slots=True)
class LateWindow:
    """One window of one kind of fact, and its close event."""

    facts: tuple[PaymentCapturedEvent | SettlementRow, ...]
    close: WindowClosedEvent


@dataclass(frozen=True, slots=True)
class LateWindows:
    """Many late payments of two kinds: paid in the window after the sale, and never paid."""

    sales: LateWindow
    payouts: LateWindow  # pays every sale
    unpaid: LateWindow  # sales that no window pays
    day: DayStartedEvent  # the first on which the unpaid ones are overdue
    flagged: frozenset[ReconciliationException]  # what the day should open, and nothing else

    def each(self) -> tuple[LateWindow, ...]:
        """In the order to post them."""
        return self.sales, self.payouts, self.unpaid

    # The entries are built when they are asked for, so that a run does not hold them while it is
    # timed.

    def paid_entries(self) -> list[JournalEntry]:
        """What the sales and the window that pays them should leave in the ledger."""
        captures = {capture.payment_ref: capture for capture in _captures(self.sales)}
        matches = (
            PaymentMatch(captures[row.payment_ref], row)
            for row in self.payouts.facts
            if isinstance(row, SettlementRow)
        )
        return [*map(build_capture_entry, captures.values()), *map(build_settlement_entry, matches)]

    def unpaid_entries(self) -> list[JournalEntry]:
        """What the sales that no window pays should leave in the ledger."""
        return [*map(build_capture_entry, _captures(self.unpaid))]


def late_windows(seed: int, payments: int, first_ref: int) -> LateWindows:
    """Build windows with `payments` payments of each kind.

    References are numbered from `first_ref` and stay below `first_ref + 2 * payments`.
    """
    if payments < MIN_ROWS:
        raise ValueError(f"payments must be at least {MIN_ROWS}: {payments}")
    rng = random.Random(seed)
    start = date(2027, 1, 1)

    def sales(window_id: str, first: int) -> list[PaymentCapturedEvent]:
        numbers = range(first, first + payments)
        return [make_capture(rng, window_id, make_ref(number)) for number in numbers]

    sold = sales("late-sales", first_ref)
    unpaid = sales("late-unpaid", first_ref + payments)
    rows = [
        row for capture in sold for row in make_rows(rng, capture, "late-payouts", scenario=None)
    ]
    return LateWindows(
        sales=_late_window(rng, "late-sales", start, sold),
        payouts=_late_window(rng, "late-payouts", start + timedelta(days=1), rows),
        unpaid=_late_window(rng, "late-unpaid", start, unpaid),
        day=DayStartedEvent(start + timedelta(days=_WAITING_DAYS)),
        flagged=frozenset(map(build_missing_in_settlement_exception, unpaid)),
    )


def _captures(window: LateWindow) -> Iterator[PaymentCapturedEvent]:
    return (fact for fact in window.facts if isinstance(fact, PaymentCapturedEvent))


def _late_window(
    rng: random.Random,
    window_id: str,
    window_date: date,
    facts: Sequence[PaymentCapturedEvent | SettlementRow],
) -> LateWindow:
    shuffled = rng.sample(facts, len(facts))
    captures = sum(isinstance(fact, PaymentCapturedEvent) for fact in facts)
    close = WindowClosedEvent(
        f"{window_id}-close", window_id, captures, len(facts) - captures, window_date
    )
    return LateWindow(tuple(shuffled), close)
