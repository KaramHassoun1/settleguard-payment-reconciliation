"""Changing the card of a payment, which others may change at the same moment."""

from domain.models.errors import PostingConflictError
from domain.models.payment_card import PaymentCard, PaymentChange
from domain.ports.payment_card_port import PaymentCardPort


def change_card(payment_card_port: PaymentCardPort, change: PaymentChange) -> PaymentCard:
    """The card after the change, or the latest card if the change was refused.

    The caller goes by the card alone, because a refused change may still be its own.
    Raises PostingConflictError if the change was refused although the card has not moved.
    """
    if payment_card_port.apply_payment_change(change):
        return change.after
    card = payment_card_port.get_payment_card(change.before.payment_ref)
    if card.revision == change.before.revision:
        # Trying again would never end.
        raise PostingConflictError(
            f"{card.payment_ref} cannot be changed, although its card has not moved: "
            "the ledger holds an entry or an exception that the card does not know of"
        )
    return card
