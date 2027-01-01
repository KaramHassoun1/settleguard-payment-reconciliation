"""Decides whether a run is right: what it matched, and what it wrote to the ledger."""

from __future__ import annotations

from collections.abc import Set
from datetime import date
from typing import NamedTuple

from application.ports import LedgerReader
from domain.matching import MatchResult, ReconException, match
from entrypoints.reports import balances_to_zero
from synthetic.generator import Dataset
from synthetic.history import LateWindows


def matches_answer_key(result: MatchResult, data: Dataset) -> bool:
    """Compares the payments that wait as well, because they are in no exception."""
    return set(result.exceptions) == data.answer_key and set(result.waiting) == data.waiting


def waiting_lines(data: Dataset) -> frozenset[tuple[date, str]]:
    """What the waiting list should hold once the window of the data is posted."""
    return frozenset((data.close.window_date, capture.payment_ref) for capture in data.waiting)


def count_expected_entries(data: Dataset) -> int:
    """The capture and settlement entries that closing the window of the data should post."""
    # Matched here, from the generated data, so that the expectation does not come from the store.
    result = match(data.captures, data.rows)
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
    ledger: LedgerReader,
    answer_key: Set[ReconException],
    waiting: Set[tuple[date, str]],
    earlier_entries: int,
    expected_entries: int,
) -> LedgerChecks:
    """Check the whole ledger, in which `earlier_entries` were there before the sample."""
    answer_key_ok = set(ledger.exceptions()) == answer_key and ledger.waiting() == waiting
    entries = ledger.entries()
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
    # A settlement for each payment of the answer key, and nothing open or waiting.
    ok: bool


def check_paid(ledger: LedgerReader, windows: LateWindows) -> PaidChecks:
    settled = sorted(e.payment_ref for e in ledger.entries() if e.kind == "settlement")
    open_exceptions, waiting = len(ledger.exceptions()), len(ledger.waiting())
    ok = settled == sorted(windows.paid) and not open_exceptions and not waiting
    return PaidChecks(len(settled), open_exceptions, waiting, ok)


class FlagChecks(NamedTuple):
    """The ledger after the day message."""

    flagged: int
    waiting: int
    # The open exceptions are those of the answer key, and nothing waits.
    ok: bool


def check_flagged(ledger: LedgerReader, windows: LateWindows) -> FlagChecks:
    exceptions, waiting = ledger.exceptions(), len(ledger.waiting())
    ok = set(exceptions) == windows.flagged and not waiting
    return FlagChecks(len(exceptions), waiting, ok)
