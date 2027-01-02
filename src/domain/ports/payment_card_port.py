"""Reading the card of a payment, and writing a change of it."""

from typing import Protocol

from domain.models.payment_card import PaymentCard, PaymentChange


class PaymentCardPort(Protocol):
    def get_payment_card(self, payment_ref: str) -> PaymentCard:
        """The latest card, or one with revision 0 if none is stored."""
        ...

    def apply_payment_change(self, change: PaymentChange) -> bool:
        """Write the change, all of it or nothing. Keeps the waiting list in step with the card.

        False if the stored card is no longer `change.before`, or if the entry exists. Also if the
        exception it opens is there already, or one that it closes is closed. If this card has not
        moved, that can only be a `garbled_reference`. It belongs to no card, so a change of another
        sale's card may have closed it.

        This call writes nothing then, except after a lost response: the change is sent again, and
        what refuses it can be its own first write, which looks like that of another. So the caller
        reads the card again after False, and goes by what it says.
        """
        ...
