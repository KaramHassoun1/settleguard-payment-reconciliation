"""Posts what one window says about one payment."""

from collections.abc import Sequence
from datetime import date

from application.ports import ExceptionWriter, PaymentCards, RowKeeper
from domain.errors import PostingConflict
from domain.events import PaymentCaptured, SettlementRow
from domain.matching import (
    PaymentFacts,
    decide,
    duplicate_capture,
    duplicate_row,
    garbled_reference,
    missing_in_ledger,
)
from domain.payments import (
    Card,
    Change,
    Closing,
    capture_payment,
    find_wrong_row,
    note_window,
    settle,
)
from domain.refs import is_valid_ref


class ReconcilePayment:
    """Windows can bring the capture and the rows of a payment in any order, and at the same moment.
    They meet at its card: a change is written only if the card is as it was read, and is decided
    again if it is not.

    A run that stops between two steps leaves nothing that a second run does not finish.
    """

    def __init__(self, cards: PaymentCards, rows: RowKeeper, exceptions: ExceptionWriter) -> None:
        self._cards = cards
        self._rows = rows
        self._exceptions = exceptions

    def __call__(self, facts: PaymentFacts, window_date: date) -> None:
        """Again changes nothing. Raises PostingConflict if the ledger does not fit the card."""
        captures, rows = facts
        if len(captures) > 1:
            evidence = [c.evidence for c in captures] + [r.evidence for r in rows]
            self._exceptions.open(duplicate_capture(captures[0].window_id, evidence))
        elif captures:
            self._post_capture(captures[0], rows, window_date)
        elif is_valid_ref(rows[0].payment_ref):
            self._post_rows(rows)
        else:
            for row in rows:
                self._exceptions.open(garbled_reference(row))

    def _post_capture(
        self, capture: PaymentCaptured, rows: Sequence[SettlementRow], window_date: date
    ) -> None:
        # Without reading the card, because nearly every payment is new when its capture comes.
        card = Card(capture.payment_ref)
        while card.capture is None:
            card = self._apply(capture_payment(card, capture, window_date, has_rows=bool(rows)))
        posted = card.capture
        if posted != capture:
            evidence = (posted.evidence, capture.evidence)
            self._exceptions.open(duplicate_capture(capture.window_id, evidence))
        if rows:
            card = self._decide(card, posted, rows)
        if posted == capture:
            # Also if it was posted already, as the run that did so may have stopped before this.
            self._decide_noted(card, posted)

    def _post_rows(self, rows: Sequence[SettlementRow]) -> None:
        payment_ref, window_id = rows[0].payment_ref, rows[0].window_id
        card = self._cards.card(payment_ref)
        if card.capture is None:
            # Before the window is noted, so that a capture that finds it noted finds every row.
            self._rows.keep_rows(rows)
        while card.capture is None and window_id not in card.noted_windows:
            card = self._apply(note_window(card, window_id))
        if card.capture is not None:
            self._decide(card, card.capture, rows)
            return
        # Only once the window is noted, so that the capture closes these. It may have done so by
        # now, and then they stay closed.
        for row in rows:
            self._exceptions.open(missing_in_ledger(row))

    def _decide_noted(self, card: Card, capture: PaymentCaptured) -> None:
        """Decide the rows that came before the capture. No window can be noted after it."""
        for window_id in sorted(card.noted_windows):
            rows = self._rows.kept_rows(card.payment_ref, window_id)
            card = self._decide(card, capture, rows)
            for row in rows:
                self._exceptions.close(Closing(missing_in_ledger(row), capture.evidence))

    def _decide(self, card: Card, capture: PaymentCaptured, rows: Sequence[SettlementRow]) -> Card:
        """Compare the rows of one window with the capture on the card. Returns the latest card."""
        decision = decide(capture, rows)
        # First, so that a payment does not stop waiting before there is an exception that says why.
        for exception in decision.exceptions:
            self._exceptions.open(exception)
        if decision.match is None:
            while card.awaiting is not None:
                card = self._apply(find_wrong_row(card, rows[0]))
            return card
        while card.settled_by is None:
            card = self._apply(settle(card, decision.match))
        row = decision.match.row
        if card.settled_by != row.evidence:
            self._exceptions.open(duplicate_row(card.settled_by, row))
        return card

    def _apply(self, change: Change) -> Card:
        """The card after the change, or the latest card if the change was refused.

        The caller goes by the card alone, because a refused change may still be its own.
        """
        if self._cards.apply(change):
            return change.after
        card = self._cards.card(change.before.payment_ref)
        if card.revision == change.before.revision:
            # Trying again would never end.
            raise PostingConflict(
                f"{card.payment_ref} cannot be changed, although its card has not moved: "
                "the ledger holds an entry or an exception that the card does not know of"
            )
        return card
