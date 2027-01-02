"""Changing the card of a payment, which others may change at the same moment."""

from domain.models.errors import PostingConflict
from domain.models.payments import Card, Change
from domain.ports.payments import PaymentCards


def change_card(cards: PaymentCards, change: Change) -> Card:
    """The card after the change, or the latest card if the change was refused.

    The caller goes by the card alone, because a refused change may still be its own.
    Raises PostingConflict if the change was refused although the card has not moved.
    """
    if cards.apply(change):
        return change.after
    card = cards.card(change.before.payment_ref)
    if card.revision == change.before.revision:
        # Trying again would never end.
        raise PostingConflict(
            f"{card.payment_ref} cannot be changed, although its card has not moved: "
            "the ledger holds an entry or an exception that the card does not know of"
        )
    return card
