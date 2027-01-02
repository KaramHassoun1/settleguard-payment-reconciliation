"""Reports a payment that has waited too long for its payout."""

from datetime import date

from domain.models.payments import flag_overdue
from domain.ports.payments import PaymentCards
from domain.services.shared.changing import change_card


class FlagPayment:
    def __init__(self, cards: PaymentCards) -> None:
        self._cards = cards

    def __call__(self, payment_ref: str, until: date) -> None:
        """Flag the payment if it waits since `until` or longer. Again changes nothing.

        Raises PostingConflict if the ledger does not fit the card.
        """
        card = self._cards.card(payment_ref)
        # By the card and not by who asks: the payment may have been settled since the list was
        # read, or wait for a capture of another window than the one that is posted.
        while card.waiting_date is not None and card.waiting_date <= until:
            card = change_card(self._cards, flag_overdue(card))
