"""Decides whether a run is right: what it matched, and what it wrote to the ledger."""

from __future__ import annotations

from collections import Counter
from collections.abc import Set
from datetime import date
from typing import NamedTuple

from domain.models.journal_entry import JournalEntry
from domain.models.payment_match import ReconciliationException, WindowMatchResult, match_window
from domain.ports.ledger_reader_port import LedgerReaderPort
from entrypoints.reports import balances_to_zero
from synthetic.generator import Dataset
from synthetic.history import LateWindows


def matches_answer_key(result: WindowMatchResult, data: Dataset) -> bool:
    """Compares the payments that wait as well, because they are in no exception."""
    return set(result.exceptions) == data.answer_key and set(result.waiting) == data.waiting


def waiting_lines(data: Dataset) -> frozenset[tuple[date, str]]:
    """What the waiting list should hold once the window of the data is posted."""
    return frozenset((data.close.window_date, capture.payment_ref) for capture in data.waiting)


def count_expected_entries(data: Dataset) -> int:
    """The capture and settlement entries that closing the window of the data should post."""
    # Matched here, from the generated data, so that the expectation does not come from the store.
    result = match_window(data.captures, data.rows)
    return len(result.postable_captures) + len(result.matches)


def count_double_posts(written: int, before: int, after: int) -> int:
    """From closing a window again: the entries this wrote, or the entries it added to the ledger,
    whichever is more.
    """
    return max(written, after - before)


class LedgerChecks(NamedTuple):
    # The exceptions and the waiting list.
    answer_key_ok: bool
    trial_balance_ok: bool
    # The entries the ledger holds beyond the earlier ones.
    posted_entries: int
    all_entries_posted: bool


def check_ledger(
    ledger_reader_port: LedgerReaderPort,
    answer_key: Set[ReconciliationException],
    waiting: Set[tuple[date, str]],
    earlier_entries: int,
    expected_entries: int,
) -> LedgerChecks:
    """Check the whole ledger, in which `earlier_entries` were there before the sample."""
    answer_key_ok = (
        set(ledger_reader_port.list_open_exceptions()) == answer_key
        and ledger_reader_port.list_waiting_payments() == waiting
    )
    entries = ledger_reader_port.list_entries()
    posted = len(entries) - earlier_entries
    return LedgerChecks(
        answer_key_ok=answer_key_ok,
        trial_balance_ok=balances_to_zero(entries),
        posted_entries=posted,
        all_entries_posted=posted == expected_entries,
    )


class PaidChecks(NamedTuple):
    """The ledger after the window that pays the late payments."""

    settlements: int
    open_exceptions: int
    waiting: int
    # The entries are those of the answer key, each of them once.
    entries_ok: bool
    # That, and nothing open or waiting.
    ok: bool


def check_paid(ledger_reader_port: LedgerReaderPort, windows: LateWindows) -> PaidChecks:
    entries = ledger_reader_port.list_entries()
    settlements = sum(entry.kind == "settlement" for entry in entries)
    entries_ok = _same_entries(entries, windows.paid_entries())
    open_exceptions, waiting = (
        len(ledger_reader_port.list_open_exceptions()),
        len(ledger_reader_port.list_waiting_payments()),
    )
    ok = entries_ok and not open_exceptions and not waiting
    return PaidChecks(settlements, open_exceptions, waiting, entries_ok, ok)


class FlagChecks(NamedTuple):
    """The ledger after the day message."""

    flagged: int
    waiting: int
    # The entries are those of the sales, which the day message leaves as they are.
    entries_ok: bool
    # That, the open exceptions are those of the answer key, and nothing waits.
    ok: bool


def check_flagged(ledger_reader_port: LedgerReaderPort, windows: LateWindows) -> FlagChecks:
    entries_ok = _same_entries(ledger_reader_port.list_entries(), windows.unpaid_entries())
    exceptions, waiting = (
        ledger_reader_port.list_open_exceptions(),
        len(ledger_reader_port.list_waiting_payments()),
    )
    # Counted, so that an exception that is listed twice is noticed.
    ok = entries_ok and Counter(exceptions) == Counter(windows.flagged) and not waiting
    return FlagChecks(len(exceptions), waiting, entries_ok, ok)


def _same_entries(found: list[JournalEntry], expected: list[JournalEntry]) -> bool:
    """Every part of every entry, and as often. The order does not count."""

    def by_id(entry: JournalEntry) -> str:
        return entry.entry_id

    return sorted(found, key=by_id) == sorted(expected, key=by_id)
