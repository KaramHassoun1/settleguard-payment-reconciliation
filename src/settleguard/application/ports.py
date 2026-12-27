"""What the use cases need from the outside world."""

from enum import StrEnum, auto
from typing import Protocol

from settleguard.domain.journal import Entry
from settleguard.domain.matching import ReconException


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
