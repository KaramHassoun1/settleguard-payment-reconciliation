"""The window rules, on in-memory ports."""

import threading
import time
from collections.abc import Iterable
from dataclasses import replace

import pytest

from settleguard.application.ports import Fact, Ledger, PostResult
from settleguard.application.windows import close_window, record_fact
from settleguard.domain.errors import FactConflict, LateFact, PostingConflict, WindowOverflow
from settleguard.domain.events import PaymentCaptured, WindowClosed
from settleguard.domain.journal import Entry, trial_balance
from settleguard.domain.matching import ReconException, match
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import generate
from tests.fakes import InMemoryFactStore, InMemoryLedger, digest_of, facts_of

DATA = generate(1, 100)
SMALL = generate(2, 20)
LATE = PaymentCaptured("late", "w1", make_ref(9999), 500, "USD", 10)


class Interrupted(Exception):
    """Stands for a process that stops part way."""


class InterruptedLedger(InMemoryLedger):
    """Stops at the given write, counting entries and exceptions."""

    def __init__(self, stop_at: int) -> None:
        super().__init__()
        self.stop_at = stop_at
        self.writes = 0

    def _count(self) -> None:
        self.writes += 1
        if self.writes == self.stop_at:
            raise Interrupted

    def post(self, entry: Entry) -> PostResult:
        self._count()
        return super().post(entry)

    def put_exception(self, e: ReconException) -> None:
        self._count()
        super().put_exception(e)


def stored(facts: Iterable[Fact]) -> InMemoryFactStore:
    store = InMemoryFactStore()
    for fact in facts:
        assert record_fact(store, fact)
    return store


def is_empty(ledger: Ledger) -> bool:
    return not (ledger.entries() or ledger.payment_statuses() or ledger.exceptions())


# Closing


@pytest.mark.parametrize("missing", [DATA.captures[0], DATA.rows[0]])
def test_a_window_waits_for_its_last_fact(missing: Fact) -> None:
    facts = stored(fact for fact in facts_of(DATA) if fact != missing)
    ledger = InMemoryLedger()
    assert close_window(facts, ledger, DATA.close) is False
    assert is_empty(ledger)
    assert facts.closed_window("w1") is None

    assert record_fact(facts, missing) is True
    assert close_window(facts, ledger, DATA.close) is True
    before = digest_of(ledger)
    assert close_window(facts, ledger, DATA.close) is True
    assert digest_of(ledger) == before


@pytest.mark.parametrize("extra", [LATE, replace(DATA.rows[0], event_id="extra")])
def test_more_facts_than_expected_post_nothing(extra: Fact) -> None:
    facts, ledger = stored([*facts_of(DATA), extra]), InMemoryLedger()
    with pytest.raises(WindowOverflow):
        close_window(facts, ledger, DATA.close)
    assert is_empty(ledger)


def test_too_many_captures_are_an_error_even_while_rows_are_missing() -> None:
    facts, ledger = stored([*DATA.captures, LATE]), InMemoryLedger()
    with pytest.raises(WindowOverflow):
        close_window(facts, ledger, DATA.close)
    assert is_empty(ledger)


def test_an_empty_window_closes() -> None:
    ledger = InMemoryLedger()
    assert close_window(InMemoryFactStore(), ledger, WindowClosed("close", "w1", 0, 0)) is True
    assert is_empty(ledger)


@pytest.mark.parametrize("workers", [1, 8])
def test_closing_reconciles_the_window(workers: int) -> None:
    facts, ledger = stored(facts_of(DATA)), InMemoryLedger()
    assert close_window(facts, ledger, DATA.close, workers) is True

    assert set(ledger.exceptions()) == DATA.answer_key
    expected = match(DATA.captures, DATA.rows)
    settled = {e.payment_ref for e in ledger.entries() if e.kind == "settlement"}
    assert settled == {m.capture.payment_ref for m in expected.matches}
    captured = {e.payment_ref for e in ledger.entries() if e.kind == "capture"}
    assert captured == {c.payment_ref for c in DATA.captures}
    totals: dict[str, int] = {}
    for (_, currency), balance in trial_balance(ledger.entries()).items():
        totals[currency] = totals.get(currency, 0) + balance
    assert totals == {"USD": 0, "EUR": 0, "JPY": 0}


def test_a_payment_captured_in_two_windows_stops_the_second() -> None:
    first = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
    facts = stored([first, replace(first, event_id="c2", window_id="w2")])
    ledger = InMemoryLedger()
    assert close_window(facts, ledger, WindowClosed("x1", "w1", 1, 0))
    before = digest_of(ledger)
    with pytest.raises(PostingConflict):
        close_window(facts, ledger, WindowClosed("x2", "w2", 1, 0))
    assert digest_of(ledger) == before


# Restarts


def test_closing_can_be_rerun_after_stopping_at_any_write() -> None:
    whole = InterruptedLedger(stop_at=0)
    close_window(stored(facts_of(SMALL)), whole, SMALL.close, workers=1)
    assert whole.writes > 20

    for stop_at in range(1, whole.writes + 1):
        facts, ledger = stored(facts_of(SMALL)), InterruptedLedger(stop_at)
        with pytest.raises(Interrupted):
            close_window(facts, ledger, SMALL.close, workers=1)
        assert close_window(facts, ledger, SMALL.close, workers=1) is True
        assert digest_of(ledger) == digest_of(whole)


def test_a_late_fact_cannot_block_a_half_posted_window() -> None:
    whole = InMemoryLedger()
    close_window(stored(facts_of(DATA)), whole, DATA.close)

    facts, ledger = stored(facts_of(DATA)), InterruptedLedger(stop_at=3)
    with pytest.raises(Interrupted):
        close_window(facts, ledger, DATA.close)
    with pytest.raises(LateFact):
        record_fact(facts, LATE)
    assert close_window(facts, ledger, DATA.close) is True
    assert digest_of(ledger) == digest_of(whole)


# Late facts


def closed_store() -> InMemoryFactStore:
    facts = stored(facts_of(DATA))
    assert close_window(facts, InMemoryLedger(), DATA.close)
    return facts


def test_a_new_fact_after_close_is_rejected() -> None:
    facts = closed_store()
    before = facts.counts("w1")
    with pytest.raises(LateFact):
        record_fact(facts, LATE)
    assert facts.counts("w1") == before
    assert not facts.contains(LATE)


def test_a_redelivery_is_not_new_before_or_after_close() -> None:
    facts = stored(facts_of(DATA))
    assert record_fact(facts, DATA.rows[0]) is False
    close_window(facts, InMemoryLedger(), DATA.close)
    assert record_fact(facts, DATA.rows[0]) is False
    assert facts.contains(DATA.rows[0])


def test_a_reused_id_is_a_conflict_before_and_after_close() -> None:
    facts = stored(facts_of(DATA))
    reused = replace(LATE, event_id=DATA.rows[0].event_id)
    with pytest.raises(FactConflict):
        record_fact(facts, reused)
    close_window(facts, InMemoryLedger(), DATA.close)
    with pytest.raises(FactConflict):
        record_fact(facts, reused)


class ClosesBeforeAdd(InMemoryFactStore):
    """Another worker closes the window between the check and the write."""

    closing: WindowClosed | None = None

    def add(self, fact: Fact) -> bool:
        if self.closing is not None:
            self.mark_closed(self.closing)
        return super().add(fact)


def test_a_fact_that_loses_the_race_with_close_is_removed() -> None:
    facts = ClosesBeforeAdd()
    for fact in facts_of(DATA):
        facts.add(fact)
    facts.closing = DATA.close
    with pytest.raises(LateFact):
        record_fact(facts, LATE)
    assert not facts.contains(LATE)
    assert close_window(facts, InMemoryLedger(), DATA.close) is True


def test_a_fact_that_close_had_counted_is_kept() -> None:
    facts = ClosesBeforeAdd()
    *others, last = facts_of(DATA)
    for fact in others:
        facts.add(fact)
    facts.closing = DATA.close
    assert record_fact(facts, last) is True
    assert facts.contains(last)


class AddsWhileClosing(InMemoryFactStore):
    """Another worker, past its own check, writes a fact while the window is closing."""

    def mark_closed(self, event: WindowClosed) -> None:
        super().mark_closed(event)
        self.add(LATE)


def test_a_fact_written_while_closing_is_never_posted() -> None:
    facts, ledger = AddsWhileClosing(), InMemoryLedger()
    for fact in facts_of(DATA):
        facts.add(fact)
    with pytest.raises(WindowOverflow):
        close_window(facts, ledger, DATA.close)
    assert is_empty(ledger)


# Threads


class SlowCaptures(InMemoryLedger):
    """Records how many captures were still unposted when each settlement started."""

    def __init__(self, captures: int) -> None:
        super().__init__()
        self._captures = captures
        self.missing_at_settlement: list[int] = []

    def post(self, entry: Entry) -> PostResult:
        if entry.kind == "capture":
            time.sleep(0.002)
        else:
            posted = sum(e.kind == "capture" for e in self.entries())
            self.missing_at_settlement.append(self._captures - posted)
        return super().post(entry)


def test_settlements_wait_for_every_capture() -> None:
    ledger = SlowCaptures(len(DATA.captures))
    close_window(stored(facts_of(DATA)), ledger, DATA.close, workers=8)
    assert ledger.missing_at_settlement
    assert set(ledger.missing_at_settlement) == {0}


@pytest.mark.parametrize("workers", [1, 8])
def test_a_failed_capture_reaches_the_caller_before_any_settlement(workers: int) -> None:
    ledger = InterruptedLedger(stop_at=5)
    with pytest.raises(Interrupted):
        close_window(stored(facts_of(DATA)), ledger, DATA.close, workers)
    assert {e.kind for e in ledger.entries()} == {"capture"}
    assert ledger.exceptions() == []


class RecordsThreads(InMemoryLedger):
    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, threading.Thread]] = []

    def post(self, entry: Entry) -> PostResult:
        self.posts.append((entry.entry_id, threading.current_thread()))
        return super().post(entry)


def test_one_worker_posts_in_order_on_the_calling_thread() -> None:
    ledger = RecordsThreads()
    close_window(stored(facts_of(DATA)), ledger, DATA.close, workers=1)
    expected = match(DATA.captures, DATA.rows)
    assert [entry_id for entry_id, _ in ledger.posts] == [
        *(f"capture:{c.payment_ref}" for c in expected.postable_captures),
        *(f"settle:{m.capture.payment_ref}" for m in expected.matches),
    ]
    assert {thread for _, thread in ledger.posts} == {threading.current_thread()}
