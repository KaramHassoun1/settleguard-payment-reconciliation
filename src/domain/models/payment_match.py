"""Decides which settlement rows settle which captured payments. Pure: no I/O, no clock."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import chain
from typing import NamedTuple

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.payment_ref import is_valid_ref


class ExceptionReason(StrEnum):
    GARBLED_REFERENCE = "garbled_reference"
    MISSING_IN_LEDGER = "missing_in_ledger"
    DUPLICATE_CAPTURE = "duplicate_capture"
    DUPLICATE_ROW = "duplicate_row"
    CURRENCY_MISMATCH = "currency_mismatch"
    AMOUNT_MISMATCH = "amount_mismatch"
    FEE_MISMATCH = "fee_mismatch"
    MISSING_IN_SETTLEMENT = "missing_in_settlement"


@dataclass(frozen=True, slots=True)
class ReconciliationException:
    window_id: str
    reason: ExceptionReason
    evidence: tuple[Evidence, ...]

    def __post_init__(self) -> None:
        # Sorted here so that the same evidence always gives the same value and ID.
        object.__setattr__(self, "evidence", tuple(sorted(self.evidence)))

    @property
    def exception_id(self) -> str:
        # As JSON, so that no character in an ID can make two lists of evidence read the same.
        encoded = json.dumps([[e.window_id, e.event_id] for e in self.evidence])
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        return f"{self.window_id}:{self.reason}:{digest[:16]}"


@dataclass(frozen=True, slots=True)
class PaymentMatch:
    capture: PaymentCapturedEvent
    row: SettlementRow


class PaymentFacts(NamedTuple):
    """What one window holds about one payment reference."""

    captures: list[PaymentCapturedEvent]
    rows: list[SettlementRow]


@dataclass(frozen=True, slots=True)
class MatchDecision:
    """What the rows of one window mean for one payment."""

    match: PaymentMatch | None  # None if no row of the window settles the payment
    exceptions: tuple[ReconciliationException, ...]


@dataclass(frozen=True, slots=True)
class WindowMatchResult:
    postable_captures: tuple[PaymentCapturedEvent, ...]
    matches: tuple[PaymentMatch, ...]
    exceptions: tuple[ReconciliationException, ...]
    # The postable captures without a row. A later window may still bring one.
    waiting: tuple[PaymentCapturedEvent, ...]


def match_window(
    captures: Iterable[PaymentCapturedEvent], rows: Iterable[SettlementRow]
) -> WindowMatchResult:
    """Match one window by itself. The result depends on the set of inputs, never on their order.

    It gives the expected result for the benchmark, the AWS check and the tests. Posting goes
    through `PaymentReconciliationService`, and both use `match_payment`.
    """
    captures, rows = list(captures), list(rows)
    _require_one_window(chain(captures, rows))

    postable: list[PaymentCapturedEvent] = []
    waiting: list[PaymentCapturedEvent] = []
    matches: list[PaymentMatch] = []
    exceptions: list[ReconciliationException] = []

    for ref, (ref_captures, ref_rows) in group_facts_by_payment(captures, rows).items():
        if not ref_captures:
            report = (
                build_missing_in_ledger_exception
                if is_valid_ref(ref)
                else build_garbled_reference_exception
            )
            exceptions.extend(map(report, ref_rows))
            continue

        capture, *others = ref_captures
        if others:
            evidence = [c.evidence for c in ref_captures] + [r.evidence for r in ref_rows]
            exceptions.append(build_duplicate_capture_exception(capture.window_id, evidence))
            continue

        postable.append(capture)
        if not ref_rows:
            waiting.append(capture)
            continue

        decision = match_payment(capture, ref_rows)
        exceptions.extend(decision.exceptions)
        if decision.match is not None:
            matches.append(decision.match)

    return WindowMatchResult(
        postable_captures=tuple(sorted(postable, key=lambda c: c.event_id)),
        matches=tuple(sorted(matches, key=lambda m: m.capture.event_id)),
        exceptions=tuple(sorted(exceptions, key=lambda e: e.exception_id)),
        waiting=tuple(sorted(waiting, key=lambda c: c.event_id)),
    )


def group_facts_by_payment(
    captures: Iterable[PaymentCapturedEvent], rows: Iterable[SettlementRow]
) -> dict[str, PaymentFacts]:
    """Group the facts by the reference they name, garbled ones included."""
    payments: defaultdict[str, PaymentFacts] = defaultdict(lambda: PaymentFacts([], []))
    for capture in captures:
        payments[capture.payment_ref].captures.append(capture)
    for row in rows:
        payments[row.payment_ref].rows.append(row)
    return dict(payments)


def match_payment(capture: PaymentCapturedEvent, rows: Sequence[SettlementRow]) -> MatchDecision:
    """Judge the rows that one window holds for the payment, whatever their order.

    The capture may come from another window. The exceptions belong to the window of the rows.
    """
    if not rows:
        raise ValueError(f"there are no rows to decide {capture.payment_ref} with")
    _require_one_window(rows)
    if other_refs := {row.payment_ref for row in rows} - {capture.payment_ref}:
        raise ValueError(f"rows for {sorted(other_refs)} cannot decide {capture.payment_ref}")

    kept, *extras = sorted(rows, key=lambda row: row.event_id)

    def report(
        reason: ExceptionReason, *events: PaymentCapturedEvent | SettlementRow
    ) -> ReconciliationException:
        return ReconciliationException(kept.window_id, reason, tuple(e.evidence for e in events))

    if any(replace(extra, event_id=kept.event_id) != kept for extra in extras):
        return MatchDecision(None, (report(ExceptionReason.DUPLICATE_ROW, capture, kept, *extras),))

    repeats = tuple(build_duplicate_row_exception(kept.evidence, extra) for extra in extras)
    reason = find_mismatch(capture, kept)
    if reason is None:
        return MatchDecision(PaymentMatch(capture, kept), repeats)
    return MatchDecision(None, (*repeats, report(reason, capture, kept)))


def find_mismatch(capture: PaymentCapturedEvent, row: SettlementRow) -> ExceptionReason | None:
    """The first reason why the row cannot settle the capture, or None. Ignores the references."""
    if row.currency != capture.currency:
        return ExceptionReason.CURRENCY_MISMATCH
    if row.gross_minor != capture.amount_minor or row.net_minor != row.gross_minor - row.fee_minor:
        return ExceptionReason.AMOUNT_MISMATCH
    if row.fee_minor != capture.expected_fee_minor:
        return ExceptionReason.FEE_MISMATCH
    return None


def build_garbled_reference_exception(row: SettlementRow) -> ReconciliationException:
    return ReconciliationException(
        row.window_id, ExceptionReason.GARBLED_REFERENCE, (row.evidence,)
    )


def build_missing_in_ledger_exception(row: SettlementRow) -> ReconciliationException:
    return ReconciliationException(
        row.window_id, ExceptionReason.MISSING_IN_LEDGER, (row.evidence,)
    )


def build_missing_in_settlement_exception(capture: PaymentCapturedEvent) -> ReconciliationException:
    return ReconciliationException(
        capture.window_id, ExceptionReason.MISSING_IN_SETTLEMENT, (capture.evidence,)
    )


def build_duplicate_row_exception(
    settled_by: Evidence, row: SettlementRow
) -> ReconciliationException:
    """For a row that repeats the one in `settled_by`, which may come from another window."""
    return ReconciliationException(
        row.window_id, ExceptionReason.DUPLICATE_ROW, (settled_by, row.evidence)
    )


def build_duplicate_capture_exception(
    window_id: str, evidence: Iterable[Evidence]
) -> ReconciliationException:
    """For the window whose capture is not posted. The evidence may name a capture of another."""
    return ReconciliationException(window_id, ExceptionReason.DUPLICATE_CAPTURE, tuple(evidence))


def _require_one_window(events: Iterable[PaymentCapturedEvent | SettlementRow]) -> None:
    window_ids = {event.window_id for event in events}
    if len(window_ids) > 1:
        raise ValueError(f"inputs must come from one window, got: {sorted(window_ids)}")
