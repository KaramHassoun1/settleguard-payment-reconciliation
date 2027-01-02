"""Posts what one window says about one payment."""

from collections.abc import Sequence
from datetime import date

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.payment_card import (
    ExceptionClosing,
    PaymentCard,
    capture_payment,
    mark_row_wrong,
    note_window_on_card,
    settle_payment,
)
from domain.models.payment_match import (
    PaymentFacts,
    build_duplicate_capture_exception,
    build_duplicate_row_exception,
    build_garbled_reference_exception,
    build_missing_in_ledger_exception,
    match_payment,
)
from domain.models.payment_ref import is_valid_ref
from domain.ports.early_row_port import EarlyRowPort
from domain.ports.exception_writer_port import ExceptionWriterPort
from domain.ports.payment_card_port import PaymentCardPort
from domain.services.shared.changing import change_card


class PaymentReconciliationService:
    """Windows can bring the capture and the rows of a payment in any order, and at the same moment.
    They meet at its card: a change is written only if the card is as it was read, and is decided
    again if it is not.

    A run that stops between two steps leaves nothing that a second run does not finish.
    """

    def __init__(
        self,
        payment_card_port: PaymentCardPort,
        early_row_port: EarlyRowPort,
        exception_writer_port: ExceptionWriterPort,
    ) -> None:
        self._payment_card_port = payment_card_port
        self._early_row_port = early_row_port
        self._exception_writer_port = exception_writer_port

    def reconcile_payment(self, facts: PaymentFacts, window_date: date) -> None:
        """Again changes nothing. Raises PostingConflictError if ledger and card do not fit."""
        captures, rows = facts
        if len(captures) > 1:
            evidence = [c.evidence for c in captures] + [r.evidence for r in rows]
            self._exception_writer_port.open_exception(
                build_duplicate_capture_exception(captures[0].window_id, evidence)
            )
        elif captures:
            self._post_capture(captures[0], rows, window_date)
        elif is_valid_ref(rows[0].payment_ref):
            self._post_rows(rows)
        else:
            for row in rows:
                self._exception_writer_port.open_exception(build_garbled_reference_exception(row))

    def _post_capture(
        self, capture: PaymentCapturedEvent, rows: Sequence[SettlementRow], window_date: date
    ) -> None:
        # Without reading the card, because nearly every payment is new when its capture comes.
        card = PaymentCard(capture.payment_ref)
        while card.capture is None:
            card = change_card(
                self._payment_card_port,
                capture_payment(card, capture, window_date, has_rows=bool(rows)),
            )
        posted = card.capture
        if posted != capture:
            evidence = (posted.evidence, capture.evidence)
            self._exception_writer_port.open_exception(
                build_duplicate_capture_exception(capture.window_id, evidence)
            )
        if rows:
            card = self._decide(card, posted, rows)
        if posted == capture:
            # Also if it was posted already, as the run that did so may have stopped before this.
            self._decide_noted(card, posted)

    def _post_rows(self, rows: Sequence[SettlementRow]) -> None:
        payment_ref, window_id = rows[0].payment_ref, rows[0].window_id
        card = self._payment_card_port.get_payment_card(payment_ref)
        if card.capture is None:
            # Before the window is noted, so that a capture that finds it noted finds every row.
            self._early_row_port.add_early_rows(rows)
        while card.capture is None and window_id not in card.noted_windows:
            card = change_card(self._payment_card_port, note_window_on_card(card, window_id))
        if card.capture is not None:
            self._decide(card, card.capture, rows)
            return
        # Only once the window is noted, so that the capture closes these. It may have done so by
        # now, and then they stay closed.
        for row in rows:
            self._exception_writer_port.open_exception(build_missing_in_ledger_exception(row))

    def _decide_noted(self, card: PaymentCard, capture: PaymentCapturedEvent) -> None:
        """Decide the rows that came before the capture. No window can be noted after it."""
        for window_id in sorted(card.noted_windows):
            rows = self._early_row_port.list_early_rows(card.payment_ref, window_id)
            card = self._decide(card, capture, rows)
            for row in rows:
                self._exception_writer_port.close_exception(
                    ExceptionClosing(build_missing_in_ledger_exception(row), capture.evidence)
                )

    def _decide(
        self, card: PaymentCard, capture: PaymentCapturedEvent, rows: Sequence[SettlementRow]
    ) -> PaymentCard:
        """Compare the rows of one window with the capture on the card. Returns the latest card."""
        decision = match_payment(capture, rows)
        # First, so that a payment does not stop waiting before there is an exception that says why.
        for exception in decision.exceptions:
            self._exception_writer_port.open_exception(exception)
        if decision.match is None:
            while card.awaiting is not None:
                card = change_card(self._payment_card_port, mark_row_wrong(card, rows[0]))
            return card
        while card.settled_by is None:
            card = change_card(self._payment_card_port, settle_payment(card, decision.match))
        row = decision.match.row
        if card.settled_by != row.evidence:
            self._exception_writer_port.open_exception(
                build_duplicate_row_exception(card.settled_by, row)
            )
        return card
