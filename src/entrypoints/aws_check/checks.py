"""Compares what the ledger holds of a window with what the matcher gives for its data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import NamedTuple

from application.ports import Fact, LedgerReader
from domain.digest import ledger_digest
from domain.journal import STATUS_CHANGES, Entry, capture_entry, settlement_entry
from domain.matching import ReconException, match
from entrypoints.aws_check.report import LedgerResult
from entrypoints.reports import balances_to_zero
from synthetic.generator import Dataset


class _Contents(NamedTuple):
    """What a ledger holds of one window."""

    entries: Sequence[Entry]
    statuses: Mapping[str, str]
    exceptions: Sequence[ReconException]
    # The references on the waiting list.
    waiting: set[str]

    def digest(self) -> str:
        return ledger_digest(self.entries, self.statuses, self.exceptions)


def check_ledger(ledger: LedgerReader, data: Dataset) -> LedgerResult:
    expected, stored = _expected(data), _stored(ledger, data)
    return LedgerResult(
        expected_digest=expected.digest(),
        digest=stored.digest(),
        expected_entries=len(expected.entries),
        entries=len(stored.entries),
        expected_exceptions=len(expected.exceptions),
        exceptions=len(stored.exceptions),
        expected_waiting=len(expected.waiting),
        waiting=len(stored.waiting),
        waiting_ok=stored.waiting == expected.waiting,
        trial_balance_ok=balances_to_zero(stored.entries),
    )


def _expected(data: Dataset) -> _Contents:
    """From the generated data alone, so that the expectation does not come from the store."""
    result = match(data.captures, data.rows)
    entries = [
        *map(capture_entry, result.postable_captures),
        *map(settlement_entry, result.matches),
    ]
    # Settlements come last, so a payment ends with the status that its last entry leaves.
    statuses = {entry.payment_ref: STATUS_CHANGES[entry.kind][1] for entry in entries}
    waiting = {capture.payment_ref for capture in data.waiting}
    return _Contents(entries, statuses, result.exceptions, waiting)


def _stored(ledger: LedgerReader, data: Dataset) -> _Contents:
    """Everything that belongs to the window, whether or not it should be there.

    An entry does not name its window. It is found by its payment or by an event behind it, also
    those that should have no entry.
    """
    facts: list[Fact] = [*data.captures, *data.rows]
    refs = {fact.payment_ref for fact in facts}
    evidence = {fact.evidence for fact in facts}
    return _Contents(
        [
            entry
            for entry in ledger.entries()
            if entry.payment_ref in refs or not evidence.isdisjoint(entry.evidence)
        ],
        {ref: status for ref, status in ledger.payment_statuses().items() if ref in refs},
        [e for e in ledger.exceptions() if e.window_id == data.close.window_id],
        # The list holds the payments of other windows too.
        {ref for _, ref in ledger.waiting() if ref in refs},
    )
