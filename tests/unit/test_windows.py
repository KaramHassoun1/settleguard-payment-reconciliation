"""The window rules, on in-memory ports."""

import threading
from collections import Counter
from dataclasses import replace
from datetime import date

import pytest

from domain.models.errors import FactConflictError, FactTooLateError, WindowOverflowError
from domain.models.events import PaymentCapturedEvent, SettlementRow, WindowClosedEvent
from domain.models.fact import Fact
from domain.models.journal_entry import build_capture_entry, calculate_trial_balance
from domain.models.payment_card import PaymentCard, PaymentChange
from domain.models.payment_match import (
    ExceptionReason,
    ReconciliationException,
    build_missing_in_ledger_exception,
    match_window,
)
from domain.models.payment_ref import make_ref
from domain.models.window_part import WindowPart
from domain.services.fact_recording_service import FactRecordingService
from synthetic.generator import generate
from tests.assembly import build_fact_posting_service, build_window_closing_service
from tests.fakes import (
    WINDOW_DATE,
    AddsBeforeClosing,
    FactInMemoryAdapter,
    Interrupted,
    InterruptedLedger,
    LedgerInMemoryAdapter,
    LosesFacts,
    contents,
    digest_of,
    facts_of,
    is_empty,
    stored,
)

# What closing in one go records.
WHOLE = WindowPart("w1", 0, 1)

DATA = generate(1, 100)
SMALL = generate(2, 20)
LATE = PaymentCapturedEvent("late", "w1", make_ref(9999), 500, "USD", 10)


# Closing


@pytest.mark.parametrize("missing", [DATA.captures[0], DATA.rows[0]])
def test_a_window_waits_for_its_last_fact(missing: Fact) -> None:
    facts = stored(fact for fact in facts_of(DATA) if fact != missing)
    ledger = LedgerInMemoryAdapter()
    assert build_window_closing_service(facts, ledger).close_window(DATA.close) is False
    assert is_empty(ledger)
    assert facts.find_window_closed_event("w1") is None
    assert facts.list_posted_parts("w1") == set()

    assert FactRecordingService(facts).record_fact(missing) is True
    assert build_window_closing_service(facts, ledger).close_window(DATA.close) is True
    assert facts.list_posted_parts("w1") == {WHOLE}
    before = digest_of(ledger)
    assert build_window_closing_service(facts, ledger).close_window(DATA.close) is True
    assert digest_of(ledger) == before
    assert facts.list_posted_parts("w1") == {WHOLE}


@pytest.mark.parametrize("extra", [LATE, replace(DATA.rows[0], event_id="extra")])
def test_more_facts_than_expected_post_nothing(extra: Fact) -> None:
    facts, ledger = stored([*facts_of(DATA), extra]), LedgerInMemoryAdapter()
    with pytest.raises(WindowOverflowError):
        build_window_closing_service(facts, ledger).close_window(DATA.close)
    assert is_empty(ledger)


def test_too_many_captures_are_an_error_even_while_rows_are_missing() -> None:
    facts, ledger = stored([*DATA.captures, LATE]), LedgerInMemoryAdapter()
    with pytest.raises(WindowOverflowError):
        build_window_closing_service(facts, ledger).close_window(DATA.close)
    assert is_empty(ledger)


def test_an_empty_window_closes() -> None:
    facts, ledger = FactInMemoryAdapter(), LedgerInMemoryAdapter()
    assert (
        build_window_closing_service(facts, ledger).close_window(
            WindowClosedEvent("close", "w1", 0, 0, WINDOW_DATE)
        )
        is True
    )
    assert is_empty(ledger)
    assert facts.list_posted_parts("w1") == {WHOLE}


@pytest.mark.parametrize("workers", [1, 8])
def test_closing_reconciles_the_window(workers: int) -> None:
    facts, ledger = stored(facts_of(DATA)), LedgerInMemoryAdapter()
    assert build_window_closing_service(facts, ledger, workers).close_window(DATA.close) is True

    assert set(ledger.list_open_exceptions()) == DATA.answer_key
    assert ledger.list_waiting_payments() == {
        (DATA.close.window_date, c.payment_ref) for c in DATA.waiting
    }
    expected = match_window(DATA.captures, DATA.rows)
    settled = {e.payment_ref for e in ledger.list_entries() if e.kind == "settlement"}
    assert settled == {m.capture.payment_ref for m in expected.matches}
    captured = {e.payment_ref for e in ledger.list_entries() if e.kind == "capture"}
    assert captured == {c.payment_ref for c in DATA.captures}
    totals: dict[str, int] = {}
    for (_, currency), balance in calculate_trial_balance(ledger.list_entries()).items():
        totals[currency] = totals.get(currency, 0) + balance
    assert totals == {"USD": 0, "EUR": 0, "JPY": 0}


def test_a_payment_captured_in_two_windows_is_an_exception_in_the_second() -> None:
    first = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    second = replace(first, event_id="c2", window_id="w2")
    facts, ledger = stored([first, second]), LedgerInMemoryAdapter()
    assert build_window_closing_service(facts, ledger).close_window(
        WindowClosedEvent("x1", "w1", 1, 0, WINDOW_DATE)
    )
    assert build_window_closing_service(facts, ledger).close_window(
        WindowClosedEvent("x2", "w2", 1, 0, WINDOW_DATE)
    )
    assert ledger.list_entries() == [build_capture_entry(first)]
    evidence = (first.evidence, second.evidence)
    assert ledger.list_open_exceptions() == [
        ReconciliationException("w2", ExceptionReason.DUPLICATE_CAPTURE, evidence)
    ]


def test_a_payment_waits_since_the_date_of_its_window() -> None:
    ledger = LedgerInMemoryAdapter()
    close = WindowClosedEvent("close", "w1", 1, 0, date(2027, 3, 9))
    assert build_window_closing_service(stored([LATE]), ledger).close_window(close)
    assert ledger.list_waiting_payments() == {(date(2027, 3, 9), LATE.payment_ref)}


@pytest.mark.parametrize("expected_captures", [0, 2])
def test_closing_a_closed_window_with_other_counts_is_a_conflict(expected_captures: int) -> None:
    facts, ledger = stored([LATE]), LedgerInMemoryAdapter()
    close = WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE)
    assert build_window_closing_service(facts, ledger).close_window(close) is True
    before = digest_of(ledger)
    with pytest.raises(FactConflictError):
        build_window_closing_service(facts, ledger).close_window(
            replace(close, expected_captures=expected_captures)
        )
    assert digest_of(ledger) == before


def test_closing_a_closed_window_with_another_date_is_a_conflict() -> None:
    facts, ledger = stored([LATE]), LedgerInMemoryAdapter()
    close = WindowClosedEvent("close", "w1", 1, 0, date(2027, 1, 1))
    assert build_window_closing_service(facts, ledger).close_window(close) is True
    before = digest_of(ledger)
    with pytest.raises(FactConflictError, match="other counts or another date"):
        build_window_closing_service(facts, ledger).close_window(
            replace(close, window_date=date(2027, 1, 2))
        )
    assert digest_of(ledger) == before


def test_another_date_is_a_conflict_while_facts_are_still_counted_short() -> None:
    facts, ledger = FactInMemoryAdapter(), LedgerInMemoryAdapter()
    facts.mark_window_closed(WindowClosedEvent("close", "w1", 1, 0, date(2027, 1, 1)))
    with pytest.raises(FactConflictError, match="other counts or another date"):
        build_window_closing_service(facts, ledger).close_window(
            WindowClosedEvent("again", "w1", 1, 0, date(2027, 1, 2))
        )


class ClosedAfterCounting(FactInMemoryAdapter):
    """The last fact arrives, and another worker closes the window, just after the first count."""

    def get_fact_counts(self, window_id: str) -> tuple[int, int]:
        counted = super().get_fact_counts(window_id)
        if self.find_window_closed_event(window_id) is None:
            self.add_fact(LATE)
            self.mark_window_closed(WindowClosedEvent("other", window_id, 1, 0, WINDOW_DATE))
        return counted


def test_a_close_that_another_worker_overtakes_is_not_a_conflict() -> None:
    facts, ledger = ClosedAfterCounting(), LedgerInMemoryAdapter()
    close = WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE)
    assert build_window_closing_service(facts, ledger).close_window(close) is False
    assert build_window_closing_service(facts, ledger).close_window(close) is True


def test_facts_lost_after_closing_are_an_error_and_not_a_reason_to_wait() -> None:
    facts, ledger = LosesFacts(), LedgerInMemoryAdapter()
    FactRecordingService(facts).record_fact(LATE)
    with pytest.raises(RuntimeError):
        build_window_closing_service(facts, ledger).close_window(
            WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE)
        )
    assert is_empty(ledger)


# Restarts


def test_closing_can_be_rerun_after_stopping_at_any_write() -> None:
    whole = InterruptedLedger(stop_at=0)
    build_window_closing_service(stored(facts_of(SMALL)), whole, workers=1).close_window(
        SMALL.close
    )
    assert whole.writes > 20

    for stop_at in range(1, whole.writes + 1):
        facts, ledger = stored(facts_of(SMALL)), InterruptedLedger(stop_at)
        with pytest.raises(Interrupted):
            build_window_closing_service(facts, ledger, workers=1).close_window(SMALL.close)
        assert facts.list_posted_parts("w1") == set()
        assert (
            build_window_closing_service(facts, ledger, workers=1).close_window(SMALL.close) is True
        )
        assert digest_of(ledger) == digest_of(whole)
        assert facts.list_posted_parts("w1") == {WHOLE}


class StopsBeforeRecording(FactInMemoryAdapter):
    """Stops once, after everything is posted and before the window is recorded as posted."""

    stops = True

    def mark_part_posted(self, part: WindowPart) -> None:
        if self.stops:
            self.stops = False
            raise Interrupted
        super().mark_part_posted(part)


def test_a_window_that_was_not_recorded_as_posted_can_be_closed_again() -> None:
    facts, ledger = StopsBeforeRecording(), LedgerInMemoryAdapter()
    FactRecordingService(facts).record_fact(LATE)
    close = WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE)
    with pytest.raises(Interrupted):
        build_window_closing_service(facts, ledger).close_window(close)
    assert facts.list_posted_parts("w1") == set()
    assert ledger.list_entries() == [build_capture_entry(LATE)]
    before = contents(ledger)

    assert build_window_closing_service(facts, ledger).close_window(close) is True

    assert facts.list_posted_parts("w1") == {WHOLE}
    assert contents(ledger) == before


def test_a_late_fact_cannot_block_a_half_posted_window() -> None:
    whole = LedgerInMemoryAdapter()
    build_window_closing_service(stored(facts_of(DATA)), whole).close_window(DATA.close)

    facts, ledger = stored(facts_of(DATA)), InterruptedLedger(stop_at=3)
    with pytest.raises(Interrupted):
        build_window_closing_service(facts, ledger).close_window(DATA.close)
    with pytest.raises(FactTooLateError):
        FactRecordingService(facts).record_fact(LATE)
    assert build_window_closing_service(facts, ledger).close_window(DATA.close) is True
    assert digest_of(ledger) == digest_of(whole)


# Late facts


def closed_store() -> FactInMemoryAdapter:
    facts = stored(facts_of(DATA))
    assert build_window_closing_service(facts, LedgerInMemoryAdapter()).close_window(DATA.close)
    return facts


def test_a_new_fact_after_close_is_rejected() -> None:
    facts = closed_store()
    before = facts.get_fact_counts("w1")
    with pytest.raises(FactTooLateError):
        FactRecordingService(facts).record_fact(LATE)
    assert facts.get_fact_counts("w1") == before
    assert LATE not in facts.list_facts_for_window("w1")[0]


def test_a_redelivery_is_not_new_before_or_after_close() -> None:
    facts = stored(facts_of(DATA))
    assert FactRecordingService(facts).record_fact(DATA.rows[0]) is False
    build_window_closing_service(facts, LedgerInMemoryAdapter()).close_window(DATA.close)
    assert FactRecordingService(facts).record_fact(DATA.rows[0]) is False


def test_a_reused_id_is_a_conflict_before_and_after_close() -> None:
    facts = stored(facts_of(DATA))
    reused = replace(LATE, event_id=DATA.rows[0].event_id)
    with pytest.raises(FactConflictError):
        FactRecordingService(facts).record_fact(reused)
    build_window_closing_service(facts, LedgerInMemoryAdapter()).close_window(DATA.close)
    with pytest.raises(FactConflictError):
        FactRecordingService(facts).record_fact(reused)


def test_an_extra_fact_accepted_just_before_the_close_is_an_overflow() -> None:
    facts, ledger = AddsBeforeClosing(LATE), LedgerInMemoryAdapter()
    for fact in facts_of(DATA):
        FactRecordingService(facts).record_fact(fact)
    for _ in range(2):
        with pytest.raises(WindowOverflowError):
            build_window_closing_service(facts, ledger).close_window(DATA.close)
        assert is_empty(ledger)
    assert LATE in facts.list_facts_for_window("w1")[0]


# Threads


class MeetingLedger(LedgerInMemoryAdapter):
    """Holds the first writes back until there are as many as `threads`, each on its own thread."""

    def __init__(self, threads: int) -> None:
        super().__init__()
        self._met = threading.Barrier(threads)
        self._first = threading.local()

    def _meet(self) -> None:
        if not hasattr(self._first, "met"):
            self._first.met = True
            self._met.wait(timeout=5)

    def apply_payment_change(self, change: PaymentChange) -> bool:
        self._meet()
        return super().apply_payment_change(change)

    def open_exception(self, e: ReconciliationException) -> None:
        self._meet()
        super().open_exception(e)


def test_as_many_payments_as_there_are_workers_are_posted_at_once() -> None:
    ledger = MeetingLedger(threads=8)
    build_window_closing_service(stored(facts_of(DATA)), ledger, workers=8).close_window(DATA.close)
    in_turn = LedgerInMemoryAdapter()
    build_window_closing_service(stored(facts_of(DATA)), in_turn, workers=1).close_window(
        DATA.close
    )
    assert digest_of(ledger) == digest_of(in_turn)


def test_garbled_rows_with_the_same_text_are_posted_at_once() -> None:
    rows = [SettlementRow(f"r{n}", "w1", "n/a", 1000, 30, 970, "USD") for n in range(40)]
    close = WindowClosedEvent("close", "w1", 0, len(rows), WINDOW_DATE)
    ledger, in_turn = MeetingLedger(threads=8), LedgerInMemoryAdapter()
    build_window_closing_service(stored(rows), ledger, workers=8).close_window(close)
    build_window_closing_service(stored(rows), in_turn, workers=1).close_window(close)
    assert contents(ledger) == contents(in_turn)
    assert set(ledger.list_open_exceptions()) == {
        ReconciliationException("w1", ExceptionReason.GARBLED_REFERENCE, (row.evidence,))
        for row in rows
    }


@pytest.mark.parametrize("workers", [1, 8])
def test_a_failed_write_reaches_the_caller(workers: int) -> None:
    ledger = InterruptedLedger(stop_at=5)
    with pytest.raises(Interrupted):
        build_window_closing_service(stored(facts_of(DATA)), ledger, workers).close_window(
            DATA.close
        )


class RecordsThreads(LedgerInMemoryAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, threading.Thread]] = []

    def apply_payment_change(self, change: PaymentChange) -> bool:
        if change.entry is not None:
            self.posts.append((change.entry.entry_id, threading.current_thread()))
        return super().apply_payment_change(change)


def test_one_worker_posts_in_order_on_the_calling_thread() -> None:
    ledger = RecordsThreads()
    build_window_closing_service(stored(facts_of(DATA)), ledger, workers=1).close_window(DATA.close)
    settled = {m.capture for m in match_window(DATA.captures, DATA.rows).matches}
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


class RecordsPayments(LedgerInMemoryAdapter):
    """Notes the payment of each card that is read or changed."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def get_payment_card(self, payment_ref: str) -> PaymentCard:
        self.seen.append(payment_ref)
        return super().get_payment_card(payment_ref)

    def apply_payment_change(self, change: PaymentChange) -> bool:
        self.seen.append(change.before.payment_ref)
        return super().apply_payment_change(change)


def test_the_payment_with_the_most_facts_is_posted_last() -> None:
    ledger = RecordsPayments()
    garbled = replace(PAYOUTS[0], event_id="garbled", payment_ref="n/a")

    build_fact_posting_service(ledger, workers=1).post_facts(
        [], [*HEAVY_ROWS, *PAYOUTS, garbled], WINDOW_DATE
    )

    heavy = HEAVY_ROWS[0].payment_ref
    first = ledger.seen.index(heavy)
    assert set(ledger.seen[:first]) == {row.payment_ref for row in PAYOUTS}
    assert set(ledger.seen[first:]) == {heavy}


class StopsAtRow(LedgerInMemoryAdapter):
    """Stops at the exception for one row, as when the time of a function runs out there."""

    def __init__(self, row: SettlementRow) -> None:
        super().__init__()
        self._row = row

    def open_exception(self, e: ReconciliationException) -> None:
        if e == build_missing_in_ledger_exception(self._row):
            raise Interrupted
        super().open_exception(e)


def test_a_payment_with_many_rows_does_not_hold_up_the_others() -> None:
    sales = [PaymentCapturedEvent(f"c{n}", "w0", make_ref(n), 1000, "USD", 30) for n in range(3)]
    ledger = StopsAtRow(HEAVY_ROWS[2])
    build_fact_posting_service(ledger, workers=1).post_facts(sales, [], WINDOW_DATE)

    with pytest.raises(Interrupted):
        build_fact_posting_service(ledger, workers=1).post_facts(
            [], [*HEAVY_ROWS, *PAYOUTS], WINDOW_DATE
        )

    assert {sale.payment_ref: "SETTLED" for sale in sales}.items() <= (
        ledger.list_payment_statuses().items()
    )
