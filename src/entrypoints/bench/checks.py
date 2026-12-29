"""Decides whether a run is right: what it matched, and what it wrote to the ledger."""

from __future__ import annotations

from collections.abc import Iterable, Set
from typing import NamedTuple

from application.ports import LedgerReader
from domain.matching import ReconException, match
from entrypoints.reports import balances_to_zero
from synthetic.generator import Dataset


def matches_answer_key(
    exceptions: Iterable[ReconException], answer_key: Set[ReconException]
) -> bool:
    return set(exceptions) == answer_key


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
    answer_key_ok: bool
    trial_balance_ok: bool
    # The entries the ledger holds beyond the earlier ones.
    posted_entries: int
    all_entries_posted: bool


def check_ledger(
    ledger: LedgerReader,
    answer_key: Set[ReconException],
    earlier_entries: int,
    expected_entries: int,
) -> LedgerChecks:
    """Check the whole ledger, in which `earlier_entries` were there before the sample."""
    answer_key_ok = matches_answer_key(ledger.exceptions(), answer_key)
    entries = ledger.entries()
    posted = len(entries) - earlier_entries
    return LedgerChecks(
        answer_key_ok=answer_key_ok,
        trial_balance_ok=balances_to_zero(entries),
        posted_entries=posted,
        all_entries_posted=posted == expected_entries,
    )
