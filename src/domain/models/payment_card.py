"""What is known of one payment, across windows, and the steps that change it.

Pure: a step takes a card and returns the change to write. It raises PostingConflictError if the
card does not allow the step, and ValueError for an event of another payment.
"""

from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum

from domain.models.amount_text import format_amount
from domain.models.errors import PostingConflictError
from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.journal_entry import (
    STATUS_CHANGES,
    JournalEntry,
    build_capture_entry,
    build_settlement_entry,
)
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_missing_in_settlement_exception,
)

_CAPTURED = STATUS_CHANGES["capture"][1]
_SETTLED = STATUS_CHANGES["settlement"][1]

# The only reasons for which an approval can post. For any other it is only stored.
_SETTLED_BY_CASE = frozenset({ExceptionReason.FEE_MISMATCH, ExceptionReason.GARBLED_REFERENCE})


class WaitingStatus(StrEnum):
    """How a captured payment stands for which no row has come."""

    WAITING = "waiting"
    OVERDUE = "overdue"


@dataclass(frozen=True, slots=True)
class PaymentCard:
    """What is known of one payment. Revision 0 is a card that is not stored yet."""

    payment_ref: str
    # Counts the changes, so that a store can tell whether a card has moved since it was read.
    revision: int = 0
    capture: PaymentCapturedEvent | None = None
    window_date: date | None = None  # of the capture's window
    status: str | None = None  # as in STATUS_CHANGES
    # None before the capture, and once a row has come, right or wrong.
    awaiting: WaitingStatus | None = None
    settled_by: Evidence | None = None
    case: int | None = None  # the case whose approval settled the payment, if one did
    noted_windows: frozenset[str] = frozenset()  # brought rows before the capture

    @property
    def waiting_date(self) -> date | None:
        """The date that the waiting list has for the payment, or None if it is not on the list."""
        return self.window_date if self.awaiting is WaitingStatus.WAITING else None


@dataclass(frozen=True, slots=True)
class CaseRef:
    """Names a case that a person approved."""

    number: int


@dataclass(frozen=True, slots=True)
class ExceptionClosing:
    """The end of an exception, and the event or the case that brought it."""

    exception: ReconciliationException
    closed_by: Evidence | CaseRef


@dataclass(frozen=True, slots=True)
class PaymentChange:
    """What one step writes, all of it or nothing. `after.revision` is `before.revision + 1`."""

    before: PaymentCard
    after: PaymentCard
    entry: JournalEntry | None = None
    opens: ReconciliationException | None = None
    closes: tuple[ExceptionClosing, ...] = ()


def capture_payment(
    card: PaymentCard, capture: PaymentCapturedEvent, window_date: date, has_rows: bool
) -> PaymentChange:
    """Post the capture. The payment waits, unless rows for it came with it or before it."""
    _require_same_payment(card, capture)
    if card.capture is not None:
        raise _conflict(card, "it has a capture already")
    waits = not has_rows and not card.noted_windows
    after = replace(
        card,
        revision=card.revision + 1,
        capture=capture,
        window_date=window_date,
        status=_CAPTURED,
        awaiting=WaitingStatus.WAITING if waits else None,
    )
    return PaymentChange(card, after, entry=build_capture_entry(capture))


def note_window_on_card(card: PaymentCard, window_id: str) -> PaymentChange:
    """Remember that the window holds rows for a payment whose capture has not come."""
    if card.capture is not None:
        raise _conflict(card, "rows are noted only before the capture")
    after = replace(
        card, revision=card.revision + 1, noted_windows=card.noted_windows | {window_id}
    )
    return PaymentChange(card, after)


def settle_payment(card: PaymentCard, match: PaymentMatch) -> PaymentChange:
    """Post the settlement, whether or not the payment was still waiting for it."""
    _require_unsettled(card, match.capture)
    row = match.row.evidence
    return PaymentChange(
        card,
        _settled(card, row),
        entry=build_settlement_entry(match),
        closes=_end_overdue(card, match.capture, row),
    )


def settle_payment_by_case(
    card: PaymentCard,
    capture: PaymentCapturedEvent,
    row: SettlementRow,
    exception: ReconciliationException,
    case: CaseRef,
) -> PaymentChange:
    """Post the settlement with the fee on the row, because a person approved the case.

    `exception` is the open one of the row, a `fee_mismatch` or a `garbled_reference`. Only a
    garbled row may name another reference than the card. Whether it stands for this sale is for
    the caller to check. The case closes the exception, and that of an overdue payment too.

    Raises PostingConflictError also if the row does not add up, and ValueError also if the
    exception has another reason or does not name the row.
    """
    _require_same_payment(card, capture)
    if exception.reason is not ExceptionReason.GARBLED_REFERENCE:
        _require_same_payment(card, row)
    if row.evidence not in exception.evidence:
        raise ValueError(
            f"{exception.exception_id} does not name the row {row.event_id!r} "
            f"of window {row.window_id!r}"
        )
    if exception.reason not in _SETTLED_BY_CASE:
        raise ValueError(f"a case cannot settle a payment for {exception.reason}")
    _require_unsettled(card, capture)
    _require_sums(card, capture, row)
    return PaymentChange(
        card,
        replace(_settled(card, row.evidence), case=case.number),
        entry=build_settlement_entry(
            PaymentMatch(capture, replace(row, payment_ref=card.payment_ref))
        ),
        closes=(ExceptionClosing(exception, case), *_end_overdue(card, capture, case)),
    )


def mark_row_wrong(card: PaymentCard, row: SettlementRow) -> PaymentChange:
    """Stop waiting. The row does not settle the payment, but has an exception of its own."""
    _require_same_payment(card, row)
    if card.capture is None or card.awaiting is None:
        raise _conflict(card, "it does not wait for a row")
    after = replace(card, revision=card.revision + 1, awaiting=None)
    return PaymentChange(card, after, closes=_end_overdue(card, card.capture, row.evidence))


def flag_payment_overdue(card: PaymentCard) -> PaymentChange:
    """Report a payment that has waited too long. A row can still settle it."""
    if card.capture is None or card.awaiting is not WaitingStatus.WAITING:
        raise _conflict(card, "only a waiting payment can become overdue")
    after = replace(card, revision=card.revision + 1, awaiting=WaitingStatus.OVERDUE)
    return PaymentChange(card, after, opens=build_missing_in_settlement_exception(card.capture))


def _require_same_payment(card: PaymentCard, event: PaymentCapturedEvent | SettlementRow) -> None:
    if event.payment_ref != card.payment_ref:
        raise ValueError(
            f"an event with reference {event.payment_ref!r} cannot change {card.payment_ref}"
        )


def _require_unsettled(card: PaymentCard, capture: PaymentCapturedEvent) -> None:
    if card.status != _CAPTURED:
        raise _conflict(card, "only a captured payment can be settled")
    if card.capture != capture:
        raise _conflict(
            card, f"its capture is not {capture.event_id!r} of window {capture.window_id!r}"
        )


def _require_sums(card: PaymentCard, capture: PaymentCapturedEvent, row: SettlementRow) -> None:
    """The fee may be another one than expected, but the row has to add up to the sale."""
    if row.currency != capture.currency:
        raise _conflict(card, f"the row is in {row.currency}, and the sale in {capture.currency}")
    sale, gross, fee, net = (
        format_amount(minor, capture.currency)
        for minor in (capture.amount_minor, row.gross_minor, row.fee_minor, row.net_minor)
    )
    if row.gross_minor != capture.amount_minor:
        raise _conflict(card, f"the row is for {gross}, and the sale for {sale}")
    if not 0 <= row.fee_minor <= row.gross_minor:
        raise _conflict(card, f"the fee of the row is {fee}, and not between 0 and {gross}")
    if row.net_minor != row.gross_minor - row.fee_minor:
        raise _conflict(
            card, f"the net amount of the row is {net}, and not {gross} minus the fee of {fee}"
        )


def _settled(card: PaymentCard, row: Evidence) -> PaymentCard:
    return replace(card, revision=card.revision + 1, status=_SETTLED, awaiting=None, settled_by=row)


def _end_overdue(
    card: PaymentCard, capture: PaymentCapturedEvent, closed_by: Evidence | CaseRef
) -> tuple[ExceptionClosing, ...]:
    """Closes what `flag_payment_overdue` opened. The same capture gives it the same ID."""
    if card.awaiting is not WaitingStatus.OVERDUE:
        return ()
    return (ExceptionClosing(build_missing_in_settlement_exception(capture), closed_by),)


def _conflict(card: PaymentCard, problem: str) -> PostingConflictError:
    state = " and ".join(filter(None, (card.status, card.awaiting))) or "not captured"
    return PostingConflictError(f"{card.payment_ref} is {state}: {problem}")
