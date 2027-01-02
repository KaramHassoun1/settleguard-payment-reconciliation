"""Decides which settlement rows settle which captured payments. Pure: no I/O, no clock."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import chain
from typing import NamedTuple

from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.refs import is_valid_ref


class ReasonCode(StrEnum):
    GARBLED_REFERENCE = "garbled_reference"
    MISSING_IN_LEDGER = "missing_in_ledger"
    DUPLICATE_CAPTURE = "duplicate_capture"
    DUPLICATE_ROW = "duplicate_row"
    CURRENCY_MISMATCH = "currency_mismatch"
    AMOUNT_MISMATCH = "amount_mismatch"
    FEE_MISMATCH = "fee_mismatch"
    MISSING_IN_SETTLEMENT = "missing_in_settlement"


@dataclass(frozen=True, slots=True)
class ReconException:
    window_id: str
    reason: ReasonCode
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
class Match:
    capture: PaymentCaptured
    row: SettlementRow


class PaymentFacts(NamedTuple):
    """What one window holds about one payment reference."""

    captures: list[PaymentCaptured]
    rows: list[SettlementRow]


@dataclass(frozen=True, slots=True)
class Decision:
    """What the rows of one window mean for one payment."""

    match: Match | None  # None if no row of the window settles the payment
    exceptions: tuple[ReconException, ...]


@dataclass(frozen=True, slots=True)
class MatchResult:
    postable_captures: tuple[PaymentCaptured, ...]
    matches: tuple[Match, ...]
    exceptions: tuple[ReconException, ...]
    # The postable captures without a row. A later window may still bring one.
    waiting: tuple[PaymentCaptured, ...]


def match(captures: Iterable[PaymentCaptured], rows: Iterable[SettlementRow]) -> MatchResult:
    """Match one window by itself. The result depends on the set of inputs, never on their order.

    It gives the expected result for the benchmark, the AWS check and the tests. Posting goes
    through `ReconcilePayment`, and both use `decide`.
    """
    captures, rows = list(captures), list(rows)
    _require_one_window(chain(captures, rows))

    postable: list[PaymentCaptured] = []
    waiting: list[PaymentCaptured] = []
    matches: list[Match] = []
    exceptions: list[ReconException] = []

    for ref, (ref_captures, ref_rows) in by_payment(captures, rows).items():
        if not ref_captures:
            report = missing_in_ledger if is_valid_ref(ref) else garbled_reference
            exceptions.extend(map(report, ref_rows))
            continue

        capture, *others = ref_captures
        if others:
            evidence = [c.evidence for c in ref_captures] + [r.evidence for r in ref_rows]
            exceptions.append(duplicate_capture(capture.window_id, evidence))
            continue

        postable.append(capture)
        if not ref_rows:
            waiting.append(capture)
            continue

        decision = decide(capture, ref_rows)
        exceptions.extend(decision.exceptions)
        if decision.match is not None:
            matches.append(decision.match)

    return MatchResult(
        postable_captures=tuple(sorted(postable, key=lambda c: c.event_id)),
        matches=tuple(sorted(matches, key=lambda m: m.capture.event_id)),
        exceptions=tuple(sorted(exceptions, key=lambda e: e.exception_id)),
        waiting=tuple(sorted(waiting, key=lambda c: c.event_id)),
    )


def by_payment(
    captures: Iterable[PaymentCaptured], rows: Iterable[SettlementRow]
) -> dict[str, PaymentFacts]:
    """Group the facts by the reference they name, garbled ones included."""
    payments: defaultdict[str, PaymentFacts] = defaultdict(lambda: PaymentFacts([], []))
    for capture in captures:
        payments[capture.payment_ref].captures.append(capture)
    for row in rows:
        payments[row.payment_ref].rows.append(row)
    return dict(payments)


def decide(capture: PaymentCaptured, rows: Sequence[SettlementRow]) -> Decision:
    """Judge the rows that one window holds for the payment, whatever their order.

    The capture may come from another window. The exceptions belong to the window of the rows.
    """
    if not rows:
        raise ValueError(f"there are no rows to decide {capture.payment_ref} with")
    _require_one_window(rows)
    if other_refs := {row.payment_ref for row in rows} - {capture.payment_ref}:
        raise ValueError(f"rows for {sorted(other_refs)} cannot decide {capture.payment_ref}")

    kept, *extras = sorted(rows, key=lambda row: row.event_id)

    def report(reason: ReasonCode, *events: PaymentCaptured | SettlementRow) -> ReconException:
        return ReconException(kept.window_id, reason, tuple(e.evidence for e in events))

    if any(replace(extra, event_id=kept.event_id) != kept for extra in extras):
        return Decision(None, (report(ReasonCode.DUPLICATE_ROW, capture, kept, *extras),))

    repeats = tuple(duplicate_row(kept.evidence, extra) for extra in extras)
    reason = mismatch(capture, kept)
    if reason is None:
        return Decision(Match(capture, kept), repeats)
    return Decision(None, (*repeats, report(reason, capture, kept)))


def mismatch(capture: PaymentCaptured, row: SettlementRow) -> ReasonCode | None:
    """The first reason why the row cannot settle the capture, or None. Ignores the references."""
    if row.currency != capture.currency:
        return ReasonCode.CURRENCY_MISMATCH
    if row.gross_minor != capture.amount_minor or row.net_minor != row.gross_minor - row.fee_minor:
        return ReasonCode.AMOUNT_MISMATCH
    if row.fee_minor != capture.expected_fee_minor:
        return ReasonCode.FEE_MISMATCH
    return None


def garbled_reference(row: SettlementRow) -> ReconException:
    return ReconException(row.window_id, ReasonCode.GARBLED_REFERENCE, (row.evidence,))


def missing_in_ledger(row: SettlementRow) -> ReconException:
    return ReconException(row.window_id, ReasonCode.MISSING_IN_LEDGER, (row.evidence,))


def missing_in_settlement(capture: PaymentCaptured) -> ReconException:
    return ReconException(capture.window_id, ReasonCode.MISSING_IN_SETTLEMENT, (capture.evidence,))


def duplicate_row(settled_by: Evidence, row: SettlementRow) -> ReconException:
    """For a row that repeats the one in `settled_by`, which may come from another window."""
    return ReconException(row.window_id, ReasonCode.DUPLICATE_ROW, (settled_by, row.evidence))


def duplicate_capture(window_id: str, evidence: Iterable[Evidence]) -> ReconException:
    """For the window whose capture is not posted. The evidence may name a capture of another."""
    return ReconException(window_id, ReasonCode.DUPLICATE_CAPTURE, tuple(evidence))


def _require_one_window(events: Iterable[PaymentCaptured | SettlementRow]) -> None:
    window_ids = {event.window_id for event in events}
    if len(window_ids) > 1:
        raise ValueError(f"inputs must come from one window, got: {sorted(window_ids)}")
