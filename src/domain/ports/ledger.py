"""Reading the whole ledger back."""

from datetime import date
from typing import Protocol

from domain.models.journal import Entry
from domain.models.matching import ReconException
from domain.models.payments import Card, Closing


class LedgerReader(Protocol):
    def entries(self) -> list[Entry]:
        """Every entry, in no particular order."""
        ...

    def payment_statuses(self) -> dict[str, str]:
        """Status by payment reference, for every payment that has one."""
        ...

    def cards(self) -> list[Card]:
        """Every card, in no particular order."""
        ...

    def waiting(self) -> set[tuple[date, str]]:
        """Every line of the waiting list: the date of the window and the payment reference."""
        ...

    def exceptions(self) -> list[ReconException]:
        """Every open exception, in no particular order."""
        ...

    def closed_exceptions(self) -> list[Closing]:
        """Every closed exception with what closed it, in no particular order."""
        ...
