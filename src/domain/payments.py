"""What is known of one payment, across windows, and the steps that change it.

Pure: a step takes a card and returns the change to write. It raises PostingConflict if the card
does not allow the step, and ValueError for an event of another payment.
"""

from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum

from domain.errors import PostingConflict
from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.journal import STATUS_CHANGES, Entry, capture_entry, settlement_entry
from domain.matching import Match, ReconException, missing_in_settlement

_CAPTURED = STATUS_CHANGES["capture"][1]
_SETTLED = STATUS_CHANGES["settlement"][1]


class Awaiting(StrEnum):
    """How a captured payment stands for which no row has come."""

    WAITING = "waiting"
    OVERDUE = "overdue"


@dataclass(frozen=True, slots=True)
class Card:
    """What is known of one payment. Revision 0 is a card that is not stored yet."""

    payment_ref: str
    # Counts the changes, so that a store can tell whether a card has moved since it was read.
    revision: int = 0
    capture: PaymentCaptured | None = None
    window_date: date | None = None  # of the capture's window
    status: str | None = None  # as in STATUS_CHANGES
    # None before the capture, and once a row has come, right or wrong.
    awaiting: Awaiting | None = None
    settled_by: Evidence | None = None
    noted_windows: frozenset[str] = frozenset()  # brought rows before the capture

    @property
    def waiting_date(self) -> date | None:
        """The date that the waiting list has for the payment, or None if it is not on the list."""
        return self.window_date if self.awaiting is Awaiting.WAITING else None


@dataclass(frozen=True, slots=True)
class Closing:
    """The end of an exception, and the event that brought it."""

    exception: ReconException
    closed_by: Evidence


@dataclass(frozen=True, slots=True)
class Change:
    """What one step writes, all of it or nothing. `after.revision` is `before.revision + 1`."""

    before: Card
    after: Card
    entry: Entry | None = None
    opens: ReconException | None = None
    closes: Closing | None = None


def capture_payment(
    card: Card, capture: PaymentCaptured, window_date: date, has_rows: bool
) -> Change:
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
        awaiting=Awaiting.WAITING if waits else None,
    )
    return Change(card, after, entry=capture_entry(capture))


def note_window(card: Card, window_id: str) -> Change:
    """Remember that the window holds rows for a payment whose capture has not come."""
    if card.capture is not None:
        raise _conflict(card, "rows are noted only before the capture")
    after = replace(
        card, revision=card.revision + 1, noted_windows=card.noted_windows | {window_id}
    )
    return Change(card, after)


def settle(card: Card, match: Match) -> Change:
    """Post the settlement, whether or not the payment was still waiting for it."""
    if card.status != _CAPTURED:
        raise _conflict(card, "only a captured payment can be settled")
    if card.capture != match.capture:
        raise _conflict(card, f"its capture is not {match.capture.evidence}")
    row = match.row.evidence
    after = replace(
        card, revision=card.revision + 1, status=_SETTLED, awaiting=None, settled_by=row
    )
    return Change(
        card, after, entry=settlement_entry(match), closes=_end_overdue(card, match.capture, row)
    )


def find_wrong_row(card: Card, row: SettlementRow) -> Change:
    """Stop waiting. The row does not settle the payment, but has an exception of its own."""
    _require_same_payment(card, row)
    if card.capture is None or card.awaiting is None:
        raise _conflict(card, "it does not wait for a row")
    after = replace(card, revision=card.revision + 1, awaiting=None)
    return Change(card, after, closes=_end_overdue(card, card.capture, row.evidence))


def flag_overdue(card: Card) -> Change:
    """Report a payment that has waited too long. A row can still settle it."""
    if card.capture is None or card.awaiting is not Awaiting.WAITING:
        raise _conflict(card, "only a waiting payment can become overdue")
    after = replace(card, revision=card.revision + 1, awaiting=Awaiting.OVERDUE)
    return Change(card, after, opens=missing_in_settlement(card.capture))


def _require_same_payment(card: Card, event: PaymentCaptured | SettlementRow) -> None:
    if event.payment_ref != card.payment_ref:
        raise ValueError(
            f"an event with reference {event.payment_ref!r} cannot change {card.payment_ref}"
        )


def _end_overdue(card: Card, capture: PaymentCaptured, row: Evidence) -> Closing | None:
    """Closes what `flag_overdue` opened. Built from the same capture, so it has the same ID."""
    if card.awaiting is not Awaiting.OVERDUE:
        return None
    return Closing(missing_in_settlement(capture), closed_by=row)


def _conflict(card: Card, problem: str) -> PostingConflict:
    state = " and ".join(filter(None, (card.status, card.awaiting))) or "not captured"
    return PostingConflict(f"{card.payment_ref} is {state}: {problem}")
