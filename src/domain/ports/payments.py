"""The cards of payments, and what is kept for those that wait."""

from collections.abc import Collection, Iterator, Sequence
from datetime import date
from typing import Protocol

from domain.models.events import SettlementRow
from domain.models.payments import Card, Change


class PaymentCards(Protocol):
    def card(self, payment_ref: str) -> Card:
        """The latest card, or one with revision 0 if none is stored."""
        ...

    def apply(self, change: Change) -> bool:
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


class CardFinder(Protocol):
    def cards_of(self, payment_refs: Collection[str]) -> dict[str, Card]:
        """The latest card of each payment, or one with revision 0 if none is stored."""
        ...


class RowKeeper(Protocol):
    """Holds the rows that came before their capture, which may come in another window."""

    def keep_rows(self, rows: Sequence[SettlementRow]) -> None:
        """Store rows whose capture is unknown. Again changes nothing."""
        ...

    def kept_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        """The rows stored for the payment from that window, in no particular order."""
        ...


class WaitingList(Protocol):
    def waiting_since(self, section: int, until: date) -> Iterator[str]:
        """References of the section that wait since `until` or longer, the oldest date first.

        Payments may leave the list while it is read.
        """
        ...
