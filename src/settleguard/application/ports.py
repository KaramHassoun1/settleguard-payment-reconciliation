"""What the use cases need from the outside world."""

from enum import StrEnum, auto
from typing import Protocol

from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.journal import Entry
from settleguard.domain.matching import ReconException

Fact = PaymentCaptured | SettlementRow


class PostResult(StrEnum):
    POSTED = auto()
    ALREADY_POSTED = auto()


class Ledger(Protocol):
    def post(self, entry: Entry) -> PostResult:
        """Write the entry and move its payment to the next status, both or neither.

        An identical entry that is already there is left alone. Raises PostingConflict if the
        entry ID holds other content, or if the payment is not in the status the entry requires.
        """
        ...

    def entries(self) -> list[Entry]:
        """Every entry, in no particular order."""
        ...

    def payment_statuses(self) -> dict[str, str]:
        """Status by payment reference."""
        ...

    def put_exception(self, e: ReconException) -> None:
        """Store an exception. Storing it again changes nothing."""
        ...

    def exceptions(self) -> list[ReconException]:
        """Every exception, in no particular order."""
        ...


class FactStore(Protocol):
    """Storage only. What a late or an extra fact means is decided by the use cases.

    An event ID is unique within its window, across captures and rows.
    """

    def add(self, fact: Fact) -> bool:
        """Store the fact. False if it was already there.

        Raises FactConflict if its ID holds other content.
        """
        ...

    def contains(self, fact: Fact) -> bool:
        """Whether the fact is stored. Raises FactConflict if its ID holds other content."""
        ...

    def remove(self, fact: Fact) -> None:
        """Delete the fact. Deleting it again changes nothing."""
        ...

    def counts(self, window_id: str) -> tuple[int, int]:
        """How many captures and how many rows the window holds."""
        ...

    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """Every capture and every row of the window, in no particular order."""
        ...

    def closed_window(self, window_id: str) -> WindowClosed | None:
        """The event that closed the window, or None while it is open."""
        ...

    def mark_closed(self, event: WindowClosed) -> None:
        """Close the window. Closing it again changes nothing.

        Raises FactConflict if it was closed with other expected counts.
        """
        ...
