"""Reports a payment that has waited too long for its payout."""

from datetime import date

from domain.models.payment_card import flag_payment_overdue
from domain.ports.payment_card_port import PaymentCardPort
from domain.services.shared.changing import change_card


class OverduePaymentService:
    def __init__(self, payment_card_port: PaymentCardPort) -> None:
        self._payment_card_port = payment_card_port

    def flag_payment(self, payment_ref: str, until: date) -> None:
        """Flag the payment if it waits since `until` or longer. Again changes nothing.

        Raises PostingConflictError if the ledger does not fit the card.
        """
        card = self._payment_card_port.get_payment_card(payment_ref)
        # By the card and not by who asks: the payment may have been settled since the list was
        # read, or wait for a capture of another window than the one that is posted.
        while card.waiting_date is not None and card.waiting_date <= until:
            card = change_card(self._payment_card_port, flag_payment_overdue(card))
