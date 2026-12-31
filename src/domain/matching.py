"""Decides which settlement rows settle which captured payments. Pure: no I/O, no clock."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum

from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.refs import is_valid_ref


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


@dataclass(frozen=True, slots=True)
class MatchResult:
    postable_captures: tuple[PaymentCaptured, ...]
    matches: tuple[Match, ...]
    exceptions: tuple[ReconException, ...]


def match(captures: Iterable[PaymentCaptured], rows: Iterable[SettlementRow]) -> MatchResult:
    """Match one window. The result depends on the set of inputs, never on their order."""
    captures, rows = list(captures), list(rows)
    window_id = _single_window(captures, rows)
    captures_by_ref = _by_ref(captures)
    rows_by_ref = _by_ref(rows)

    postable: list[PaymentCaptured] = []
    matches: list[Match] = []
    exceptions: list[ReconException] = []

    def report(reason: ReasonCode, *events: PaymentCaptured | SettlementRow) -> None:
        exceptions.append(ReconException(window_id, reason, tuple(e.evidence for e in events)))

    for ref, ref_rows in rows_by_ref.items():
        if not is_valid_ref(ref):
            for row in ref_rows:
                report(ReasonCode.GARBLED_REFERENCE, row)
        elif ref not in captures_by_ref:
            for row in ref_rows:
                report(ReasonCode.MISSING_IN_LEDGER, row)

    for ref, ref_captures in captures_by_ref.items():
        ref_rows = rows_by_ref.get(ref, [])
        if len(ref_captures) > 1:
            report(ReasonCode.DUPLICATE_CAPTURE, *ref_captures, *ref_rows)
            continue

        capture = ref_captures[0]
        postable.append(capture)
        if not ref_rows:
            report(ReasonCode.MISSING_IN_SETTLEMENT, capture)
            continue

        kept, *extras = sorted(ref_rows, key=lambda row: row.event_id)
        if any(replace(extra, event_id=kept.event_id) != kept for extra in extras):
            report(ReasonCode.DUPLICATE_ROW, capture, kept, *extras)
            continue

        for extra in extras:
            report(ReasonCode.DUPLICATE_ROW, kept, extra)
        mismatch = _mismatch(capture, kept)
        if mismatch is None:
            matches.append(Match(capture, kept))
        else:
            report(mismatch, capture, kept)

    return MatchResult(
        postable_captures=tuple(sorted(postable, key=lambda c: c.event_id)),
        matches=tuple(sorted(matches, key=lambda m: m.capture.event_id)),
        exceptions=tuple(sorted(exceptions, key=lambda e: e.exception_id)),
    )


def _single_window(captures: list[PaymentCaptured], rows: list[SettlementRow]) -> str:
    window_ids = {c.window_id for c in captures} | {r.window_id for r in rows}
    if len(window_ids) > 1:
        raise ValueError(f"inputs must come from one window, got: {sorted(window_ids)}")
    # With no inputs there is nothing to report, so the ID is never used.
    return next(iter(window_ids), "")


def _by_ref[T: (PaymentCaptured, SettlementRow)](events: list[T]) -> dict[str, list[T]]:
    groups: defaultdict[str, list[T]] = defaultdict(list)
    for event in events:
        groups[event.payment_ref].append(event)
    return groups


def _mismatch(capture: PaymentCaptured, row: SettlementRow) -> ReasonCode | None:
    if row.currency != capture.currency:
        return ReasonCode.CURRENCY_MISMATCH
    if row.gross_minor != capture.amount_minor or row.net_minor != row.gross_minor - row.fee_minor:
        return ReasonCode.AMOUNT_MISMATCH
    if row.fee_minor != capture.expected_fee_minor:
        return ReasonCode.FEE_MISMATCH
    return None
