"""Hypothesis strategies for the events of one window, and of several with day messages."""

from datetime import timedelta
from itertools import chain

from hypothesis import strategies as st

from domain.models.events import (
    DayStartedEvent,
    Event,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.payment_ref import make_ref
from tests.fakes import WINDOW_DATE, window_of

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
def deliveries(draw: st.DrawFn) -> tuple[list[Event], list[Event]]:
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
        *(PaymentCapturedEvent(f"c{i}", "w1", *fields) for i, fields in enumerate(captures)),
        *(
            SettlementRow(f"r{i}", "w1", ref, gross, fee, gross - fee, currency)
            for i, (ref, gross, currency, fee) in enumerate(rows)
        ),
        WindowClosedEvent("close", "w1", len(captures), len(rows), WINDOW_DATE),
    ]
    repeats = draw(st.lists(st.sampled_from(events), max_size=8))
    return events, draw(st.permutations(events + repeats))


# What a worker takes in one go: the events of a window, its close event last, or a day message.
type Step = tuple[Event, ...]

_WINDOW_IDS = ("w1", "w2", "w3")
_WINDOWS = st.sampled_from(_WINDOW_IDS)
_LATE_PAYMENTS = st.tuples(st.sampled_from([make_ref(number) for number in range(1, 5)]), *_TERMS)


@st.composite
def _steps(draw: st.DrawFn, captured_in_two: bool) -> list[Step]:
    """Three windows and up to three day messages. Most rows fit a capture of any window.

    A reference is captured again in some window if `captured_in_two` allows it, and otherwise only
    in the window that holds it already.
    """
    captures: dict[str, list[_Payment]] = {window_id: [] for window_id in _WINDOW_IDS}
    rows: dict[str, list[_Payment]] = {window_id: [] for window_id in _WINDOW_IDS}
    for payment in draw(st.lists(_LATE_PAYMENTS, min_size=1, unique_by=lambda p: p[0])):
        captured_in = draw(_WINDOWS)
        captures[captured_in].append(payment)
        if draw(st.sampled_from([False, True] if captured_in_two else [False] * 7 + [True])):
            again_in = draw(_WINDOWS) if captured_in_two else captured_in
            captures[again_in].append(draw(_claims(payment)))
        for _ in range(draw(st.sampled_from([1, 1, 2, 0, 3]))):
            rows[draw(_WINDOWS)].append(draw(_claims(payment)))
    for payment in draw(st.one_of(st.just([]), st.lists(_LATE_PAYMENTS, max_size=2))):
        rows[draw(_WINDOWS)].append(payment)

    dates = {w: WINDOW_DATE + timedelta(draw(st.integers(0, 12))) for w in _WINDOW_IDS}
    # Often the last day on which the payments of a window may wait, or the one that flags them.
    limits = [day + timedelta(waited) for day in dates.values() for waited in (6, 7)]
    any_day = st.integers(0, 20).map(lambda days: WINDOW_DATE + timedelta(days))
    day_count = draw(st.sampled_from([1, 2, 3, 0]))
    days = [draw(st.one_of(st.sampled_from(limits), any_day)) for _ in range(day_count)]

    # Numbered from 1 in each window, as a provider may do it in each of its files.
    windows = [
        window_of(
            window_id,
            dates[window_id],
            [
                *(
                    PaymentCapturedEvent(f"c{i}", window_id, *fields)
                    for i, fields in enumerate(captures[window_id], start=1)
                ),
                *(
                    SettlementRow(f"r{i}", window_id, ref, gross, fee, gross - fee, currency)
                    for i, (ref, gross, currency, fee) in enumerate(rows[window_id], start=1)
                ),
            ],
        )
        for window_id in _WINDOW_IDS
    ]
    return [*windows, *((DayStartedEvent(day),) for day in days)]


@st.composite
def history_deliveries(
    draw: st.DrawFn, *, mixed: bool, captured_in_two: bool = False
) -> list[Event]:
    """Every event of a few windows and days, in any order and some more than once.

    Either all events are mixed, or the windows and days come one after the other. A test needs
    both: if all are mixed, most windows are complete only at the end, after every day message.
    Many are without repeats, because a repeat can make up for what the order broke.
    """
    steps = draw(_steps(captured_in_two))
    if not mixed:
        repeated = draw(st.one_of(st.just([]), st.lists(st.sampled_from(steps), max_size=3)))
        return list(chain(*draw(st.permutations(steps + repeated))))
    events = list(chain(*steps))
    repeats = draw(st.one_of(st.just([]), st.lists(st.sampled_from(events), max_size=8)))
    return draw(st.permutations(events + repeats))
