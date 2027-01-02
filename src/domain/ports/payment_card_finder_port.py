"""Reading the cards of many payments at once."""

from collections.abc import Collection
from typing import Protocol

from domain.models.payment_card import PaymentCard


class PaymentCardFinderPort(Protocol):
    def list_payment_cards_by_ref(self, payment_refs: Collection[str]) -> dict[str, PaymentCard]:
        """The latest card of each payment, or one with revision 0 if none is stored."""
        ...
