"""The window rules, on in-memory ports."""

import threading
from collections import Counter
from dataclasses import replace
from datetime import date

import pytest

from domain.models.errors import FactConflict, LateFact, WindowOverflow
from domain.models.events import PaymentCaptured, SettlementRow, WindowClosed
from domain.models.facts import Fact
from domain.models.journal import capture_entry, trial_balance
from domain.models.matching import ReasonCode, ReconException, match, missing_in_ledger
from domain.models.parts import Part
from domain.models.payments import Card, Change
from domain.models.refs import make_ref
from domain.services.record_fact import RecordFact
from synthetic.generator import generate
from tests.assembly import close_window, post_facts
from tests.fakes import (
    WINDOW_DATE,
    AddsBeforeClosing,
    InMemoryFactStore,
    InMemoryLedger,
    Interrupted,
    InterruptedLedger,
    LosesFacts,
    contents,
    digest_of,
    facts_of,
    is_empty,
    stored,
)

# What closing in one go records.
WHOLE = Part("w1", 0, 1)

DATA = generate(1, 100)
SMALL = generate(2, 20)
LATE = PaymentCaptured("late", "w1", make_ref(9999), 500, "USD", 10)


# Closing


@pytest.mark.parametrize("missing", [DATA.captures[0], DATA.rows[0]])
def test_a_window_waits_for_its_last_fact(missing: Fact) -> None:
    facts = stored(fact for fact in facts_of(DATA) if fact != missing)
    ledger = InMemoryLedger()
    assert close_window(facts, ledger)(DATA.close) is False
    assert is_empty(ledger)
    assert facts.closed_window("w1") is None
    assert facts.posted_parts("w1") == set()

    assert RecordFact(facts)(missing) is True
    assert close_window(facts, ledger)(DATA.close) is True
    assert facts.posted_parts("w1") == {WHOLE}
    before = digest_of(ledger)
    assert close_window(facts, ledger)(DATA.close) is True
    assert digest_of(ledger) == before
    assert facts.posted_parts("w1") == {WHOLE}


@pytest.mark.parametrize("extra", [LATE, replace(DATA.rows[0], event_id="extra")])
def test_more_facts_than_expected_post_nothing(extra: Fact) -> None:
    facts, ledger = stored([*facts_of(DATA), extra]), InMemoryLedger()
    with pytest.raises(WindowOverflow):
        close_window(facts, ledger)(DATA.close)
    assert is_empty(ledger)


def test_too_many_captures_are_an_error_even_while_rows_are_missing() -> None:
    facts, ledger = stored([*DATA.captures, LATE]), InMemoryLedger()
    with pytest.raises(WindowOverflow):
        close_window(facts, ledger)(DATA.close)
    assert is_empty(ledger)


def test_an_empty_window_closes() -> None:
    facts, ledger = InMemoryFactStore(), InMemoryLedger()
    assert close_window(facts, ledger)(WindowClosed("close", "w1", 0, 0, WINDOW_DATE)) is True
    assert is_empty(ledger)
    assert facts.posted_parts("w1") == {WHOLE}


@pytest.mark.parametrize("workers", [1, 8])
def test_closing_reconciles_the_window(workers: int) -> None:
    facts, ledger = stored(facts_of(DATA)), InMemoryLedger()
    assert close_window(facts, ledger, workers)(DATA.close) is True

    assert set(ledger.exceptions()) == DATA.answer_key
    assert ledger.waiting() == {(DATA.close.window_date, c.payment_ref) for c in DATA.waiting}
    expected = match(DATA.captures, DATA.rows)
    settled = {e.payment_ref for e in ledger.entries() if e.kind == "settlement"}
    assert settled == {m.capture.payment_ref for m in expected.matches}
    captured = {e.payment_ref for e in ledger.entries() if e.kind == "capture"}
    assert captured == {c.payment_ref for c in DATA.captures}
    totals: dict[str, int] = {}
    for (_, currency), balance in trial_balance(ledger.entries()).items():
        totals[currency] = totals.get(currency, 0) + balance
    assert totals == {"USD": 0, "EUR": 0, "JPY": 0}


def test_a_payment_captured_in_two_windows_is_an_exception_in_the_second() -> None:
    first = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
    second = replace(first, event_id="c2", window_id="w2")
    facts, ledger = stored([first, second]), InMemoryLedger()
    assert close_window(facts, ledger)(WindowClosed("x1", "w1", 1, 0, WINDOW_DATE))
    assert close_window(facts, ledger)(WindowClosed("x2", "w2", 1, 0, WINDOW_DATE))
    assert ledger.entries() == [capture_entry(first)]
    evidence = (first.evidence, second.evidence)
    assert ledger.exceptions() == [ReconException("w2", ReasonCode.DUPLICATE_CAPTURE, evidence)]


def test_a_payment_waits_since_the_date_of_its_window() -> None:
    ledger = InMemoryLedger()
    close = WindowClosed("close", "w1", 1, 0, date(2027, 3, 9))
    assert close_window(stored([LATE]), ledger)(close)
    assert ledger.waiting() == {(date(2027, 3, 9), LATE.payment_ref)}


@pytest.mark.parametrize("expected_captures", [0, 2])
def test_closing_a_closed_window_with_other_counts_is_a_conflict(expected_captures: int) -> None:
    facts, ledger = stored([LATE]), InMemoryLedger()
    close = WindowClosed("close", "w1", 1, 0, WINDOW_DATE)
    assert close_window(facts, ledger)(close) is True
    before = digest_of(ledger)
    with pytest.raises(FactConflict):
        close_window(facts, ledger)(replace(close, expected_captures=expected_captures))
    assert digest_of(ledger) == before


def test_closing_a_closed_window_with_another_date_is_a_conflict() -> None:
    facts, ledger = stored([LATE]), InMemoryLedger()
    close = WindowClosed("close", "w1", 1, 0, date(2027, 1, 1))
    assert close_window(facts, ledger)(close) is True
    before = digest_of(ledger)
    with pytest.raises(FactConflict, match="other counts or another date"):
        close_window(facts, ledger)(replace(close, window_date=date(2027, 1, 2)))
    assert digest_of(ledger) == before


def test_another_date_is_a_conflict_while_facts_are_still_counted_short() -> None:
    facts, ledger = InMemoryFactStore(), InMemoryLedger()
    facts.mark_closed(WindowClosed("close", "w1", 1, 0, date(2027, 1, 1)))
    with pytest.raises(FactConflict, match="other counts or another date"):
        close_window(facts, ledger)(WindowClosed("again", "w1", 1, 0, date(2027, 1, 2)))


class ClosedAfterCounting(InMemoryFactStore):
    """The last fact arrives, and another worker closes the window, just after the first count."""

    def counts(self, window_id: str) -> tuple[int, int]:
        counted = super().counts(window_id)
        if self.closed_window(window_id) is None:
            self.add(LATE)
            self.mark_closed(WindowClosed("other", window_id, 1, 0, WINDOW_DATE))
        return counted


def test_a_close_that_another_worker_overtakes_is_not_a_conflict() -> None:
    facts, ledger = ClosedAfterCounting(), InMemoryLedger()
    close = WindowClosed("close", "w1", 1, 0, WINDOW_DATE)
    assert close_window(facts, ledger)(close) is False
    assert close_window(facts, ledger)(close) is True


def test_facts_lost_after_closing_are_an_error_and_not_a_reason_to_wait() -> None:
    facts, ledger = LosesFacts(), InMemoryLedger()
    RecordFact(facts)(LATE)
    with pytest.raises(RuntimeError):
        close_window(facts, ledger)(WindowClosed("close", "w1", 1, 0, WINDOW_DATE))
    assert is_empty(ledger)


# Restarts


def test_closing_can_be_rerun_after_stopping_at_any_write() -> None:
    whole = InterruptedLedger(stop_at=0)
    close_window(stored(facts_of(SMALL)), whole, workers=1)(SMALL.close)
    assert whole.writes > 20

    for stop_at in range(1, whole.writes + 1):
        facts, ledger = stored(facts_of(SMALL)), InterruptedLedger(stop_at)
        with pytest.raises(Interrupted):
            close_window(facts, ledger, workers=1)(SMALL.close)
        assert facts.posted_parts("w1") == set()
        assert close_window(facts, ledger, workers=1)(SMALL.close) is True
        assert digest_of(ledger) == digest_of(whole)
        assert facts.posted_parts("w1") == {WHOLE}


class StopsBeforeRecording(InMemoryFactStore):
    """Stops once, after everything is posted and before the window is recorded as posted."""

    stops = True

    def mark_posted(self, part: Part) -> None:
        if self.stops:
            self.stops = False
            raise Interrupted
        super().mark_posted(part)


def test_a_window_that_was_not_recorded_as_posted_can_be_closed_again() -> None:
    facts, ledger = StopsBeforeRecording(), InMemoryLedger()
    RecordFact(facts)(LATE)
    close = WindowClosed("close", "w1", 1, 0, WINDOW_DATE)
    with pytest.raises(Interrupted):
        close_window(facts, ledger)(close)
    assert facts.posted_parts("w1") == set()
    assert ledger.entries() == [capture_entry(LATE)]
    before = contents(ledger)

    assert close_window(facts, ledger)(close) is True

    assert facts.posted_parts("w1") == {WHOLE}
    assert contents(ledger) == before


def test_a_late_fact_cannot_block_a_half_posted_window() -> None:
    whole = InMemoryLedger()
    close_window(stored(facts_of(DATA)), whole)(DATA.close)

    facts, ledger = stored(facts_of(DATA)), InterruptedLedger(stop_at=3)
    with pytest.raises(Interrupted):
        close_window(facts, ledger)(DATA.close)
    with pytest.raises(LateFact):
        RecordFact(facts)(LATE)
    assert close_window(facts, ledger)(DATA.close) is True
    assert digest_of(ledger) == digest_of(whole)


# Late facts


def closed_store() -> InMemoryFactStore:
    facts = stored(facts_of(DATA))
    assert close_window(facts, InMemoryLedger())(DATA.close)
    return facts


def test_a_new_fact_after_close_is_rejected() -> None:
    facts = closed_store()
    before = facts.counts("w1")
    with pytest.raises(LateFact):
        RecordFact(facts)(LATE)
    assert facts.counts("w1") == before
    assert LATE not in facts.load("w1")[0]


def test_a_redelivery_is_not_new_before_or_after_close() -> None:
    facts = stored(facts_of(DATA))
    assert RecordFact(facts)(DATA.rows[0]) is False
    close_window(facts, InMemoryLedger())(DATA.close)
    assert RecordFact(facts)(DATA.rows[0]) is False


def test_a_reused_id_is_a_conflict_before_and_after_close() -> None:
    facts = stored(facts_of(DATA))
    reused = replace(LATE, event_id=DATA.rows[0].event_id)
    with pytest.raises(FactConflict):
        RecordFact(facts)(reused)
    close_window(facts, InMemoryLedger())(DATA.close)
    with pytest.raises(FactConflict):
        RecordFact(facts)(reused)


def test_an_extra_fact_accepted_just_before_the_close_is_an_overflow() -> None:
    facts, ledger = AddsBeforeClosing(LATE), InMemoryLedger()
    for fact in facts_of(DATA):
        RecordFact(facts)(fact)
    for _ in range(2):
        with pytest.raises(WindowOverflow):
            close_window(facts, ledger)(DATA.close)
        assert is_empty(ledger)
    assert LATE in facts.load("w1")[0]


# Threads


class MeetingLedger(InMemoryLedger):
    """Holds the first writes back until there are as many as `threads`, each on its own thread."""

    def __init__(self, threads: int) -> None:
        super().__init__()
        self._met = threading.Barrier(threads)
        self._first = threading.local()

    def _meet(self) -> None:
        if not hasattr(self._first, "met"):
            self._first.met = True
            self._met.wait(timeout=5)

    def apply(self, change: Change) -> bool:
        self._meet()
        return super().apply(change)

    def open(self, e: ReconException) -> None:
        self._meet()
        super().open(e)


def test_as_many_payments_as_there_are_workers_are_posted_at_once() -> None:
    ledger = MeetingLedger(threads=8)
    close_window(stored(facts_of(DATA)), ledger, workers=8)(DATA.close)
    in_turn = InMemoryLedger()
    close_window(stored(facts_of(DATA)), in_turn, workers=1)(DATA.close)
    assert digest_of(ledger) == digest_of(in_turn)


def test_garbled_rows_with_the_same_text_are_posted_at_once() -> None:
    rows = [SettlementRow(f"r{n}", "w1", "n/a", 1000, 30, 970, "USD") for n in range(40)]
    close = WindowClosed("close", "w1", 0, len(rows), WINDOW_DATE)
    ledger, in_turn = MeetingLedger(threads=8), InMemoryLedger()
    close_window(stored(rows), ledger, workers=8)(close)
    close_window(stored(rows), in_turn, workers=1)(close)
    assert contents(ledger) == contents(in_turn)
    assert set(ledger.exceptions()) == {
        ReconException("w1", ReasonCode.GARBLED_REFERENCE, (row.evidence,)) for row in rows
    }


@pytest.mark.parametrize("workers", [1, 8])
def test_a_failed_write_reaches_the_caller(workers: int) -> None:
    ledger = InterruptedLedger(stop_at=5)
    with pytest.raises(Interrupted):
        close_window(stored(facts_of(DATA)), ledger, workers)(DATA.close)


class RecordsThreads(InMemoryLedger):
    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, threading.Thread]] = []

    def apply(self, change: Change) -> bool:
        if change.entry is not None:
            self.posts.append((change.entry.entry_id, threading.current_thread()))
        return super().apply(change)


def test_one_worker_posts_in_order_on_the_calling_thread() -> None:
    ledger = RecordsThreads()
    close_window(stored(facts_of(DATA)), ledger, workers=1)(DATA.close)
    settled = {m.capture for m in match(DATA.captures, DATA.rows).matches}
    facts = Counter(fact.payment_ref for fact in facts_of(DATA))
    # One payment after the other, each of them to its end, those with the fewest facts first.
    assert [entry_id for entry_id, _ in ledger.posts] == [
        f"{kind}:{capture.payment_ref}"
        for capture in sorted(DATA.captures, key=lambda c: facts[c.payment_ref])
        for kind in ("capture", "settle")
        if kind == "capture" or capture in settled
    ]
    assert {thread for _, thread in ledger.posts} == {threading.current_thread()}


# The payment with many rows, and then payouts for sales of an earlier window, one row each.
HEAVY_ROWS = [
    SettlementRow(f"heavy{n}", "w1", make_ref(9999), 1000, 30, 970, "USD") for n in range(5)
]
PAYOUTS = [SettlementRow(f"r{n}", "w1", make_ref(n), 1000, 30, 970, "USD") for n in range(3)]


class RecordsPayments(InMemoryLedger):
    """Notes the payment of each card that is read or changed."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def card(self, payment_ref: str) -> Card:
        self.seen.append(payment_ref)
        return super().card(payment_ref)

    def apply(self, change: Change) -> bool:
        self.seen.append(change.before.payment_ref)
        return super().apply(change)


def test_the_payment_with_the_most_facts_is_posted_last() -> None:
    ledger = RecordsPayments()
    garbled = replace(PAYOUTS[0], event_id="garbled", payment_ref="n/a")

    post_facts(ledger, workers=1)([], [*HEAVY_ROWS, *PAYOUTS, garbled], WINDOW_DATE)

    heavy = HEAVY_ROWS[0].payment_ref
    first = ledger.seen.index(heavy)
    assert set(ledger.seen[:first]) == {row.payment_ref for row in PAYOUTS}
    assert set(ledger.seen[first:]) == {heavy}


class StopsAtRow(InMemoryLedger):
    """Stops at the exception for one row, as when the time of a function runs out there."""

    def __init__(self, row: SettlementRow) -> None:
        super().__init__()
        self._row = row

    def open(self, e: ReconException) -> None:
        if e == missing_in_ledger(self._row):
            raise Interrupted
        super().open(e)


def test_a_payment_with_many_rows_does_not_hold_up_the_others() -> None:
    sales = [PaymentCaptured(f"c{n}", "w0", make_ref(n), 1000, "USD", 30) for n in range(3)]
    ledger = StopsAtRow(HEAVY_ROWS[2])
    post_facts(ledger, workers=1)(sales, [], WINDOW_DATE)

    with pytest.raises(Interrupted):
        post_facts(ledger, workers=1)([], [*HEAVY_ROWS, *PAYOUTS], WINDOW_DATE)

    assert {sale.payment_ref: "SETTLED" for sale in sales}.items() <= (
        ledger.payment_statuses().items()
    )
