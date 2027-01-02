"""Reading the whole ledger back."""

from datetime import date
from typing import Protocol

from domain.models.journal_entry import JournalEntry
from domain.models.payment_card import ExceptionClosing, PaymentCard
from domain.models.payment_match import ReconciliationException


class LedgerReaderPort(Protocol):
    def list_entries(self) -> list[JournalEntry]:
        """Every entry, in no particular order."""
        ...

    def list_payment_statuses(self) -> dict[str, str]:
        """Status by payment reference, for every payment that has one."""
        ...

    def list_payment_cards(self) -> list[PaymentCard]:
        """Every card, in no particular order."""
        ...

    def list_waiting_payments(self) -> set[tuple[date, str]]:
        """Every line of the waiting list: the date of the window and the payment reference."""
        ...

    def list_open_exceptions(self) -> list[ReconciliationException]:
        """Every open exception, in no particular order."""
        ...

    def list_closed_exceptions(self) -> list[ExceptionClosing]:
        """Every closed exception with what closed it, in no particular order."""
        ...
