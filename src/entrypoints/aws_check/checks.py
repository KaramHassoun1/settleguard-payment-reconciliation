"""Compares what the ledger holds of the windows of a check with what their data says."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import NamedTuple

from domain.models.fact import Fact
from domain.models.journal_entry import (
    STATUS_CHANGES,
    JournalEntry,
    build_capture_entry,
    build_settlement_entry,
)
from domain.models.ledger_digest import calculate_ledger_digest
from domain.models.payment_match import PaymentMatch, ReconciliationException, match_window
from domain.ports.ledger_reader_port import LedgerReaderPort
from entrypoints.aws_check.late import LatePayouts
from entrypoints.aws_check.report import LedgerResult
from entrypoints.reports import balances_to_zero
from synthetic.generator import Dataset


class _Contents(NamedTuple):
    """What a ledger holds of one window."""

    entries: Sequence[JournalEntry]
    statuses: Mapping[str, str]
    exceptions: Sequence[ReconciliationException]
    # The references on the waiting list.
    waiting: set[str]

    def digest(self) -> str:
        return calculate_ledger_digest(self.entries, self.statuses, self.exceptions)


def check_ledger(
    ledger_reader_port: LedgerReaderPort, data: Dataset, late: LatePayouts | None = None
) -> LedgerResult:
    """`late` is the second window, if one was sent."""
    expected, stored = _expected(data, late), _stored(ledger_reader_port, data, late)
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


def _expected(data: Dataset, late: LatePayouts | None) -> _Contents:
    """From the generated data alone, so that the expectation does not come from the store."""
    result = match_window(data.captures, data.rows)
    # A late row is correct, so it settles the payment that it names.
    waiting = {capture.payment_ref: capture for capture in data.waiting}
    paid = [PaymentMatch(waiting.pop(row.payment_ref), row) for row in (late.rows if late else ())]
    entries = [
        *map(build_capture_entry, result.postable_captures),
        *map(build_settlement_entry, (*result.matches, *paid)),
    ]
    # Settlements come last, so a payment ends with the status that its last entry leaves.
    statuses = {entry.payment_ref: STATUS_CHANGES[entry.kind][1] for entry in entries}
    return _Contents(entries, statuses, result.exceptions, set(waiting))


def _stored(
    ledger_reader_port: LedgerReaderPort, data: Dataset, late: LatePayouts | None
) -> _Contents:
    """Everything that belongs to the windows, whether or not it should be there.

    An entry does not name its window. It is found by its payment or by an event behind it, also
    those that should have no entry.
    """
    facts: list[Fact] = [*data.captures, *data.rows, *(late.rows if late else ())]
    windows = {fact.window_id for fact in facts}
    refs = {fact.payment_ref for fact in facts}
    evidence = {fact.evidence for fact in facts}
    return _Contents(
        [
            entry
            for entry in ledger_reader_port.list_entries()
            if entry.payment_ref in refs or not evidence.isdisjoint(entry.evidence)
        ],
        {
            ref: status
            for ref, status in ledger_reader_port.list_payment_statuses().items()
            if ref in refs
        },
        [e for e in ledger_reader_port.list_open_exceptions() if e.window_id in windows],
        # The list holds the payments of other windows too.
        {ref for _, ref in ledger_reader_port.list_waiting_payments() if ref in refs},
    )
