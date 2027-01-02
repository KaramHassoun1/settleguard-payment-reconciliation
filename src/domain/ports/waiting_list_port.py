"""Which payments have waited since a date."""

from collections.abc import Iterator
from datetime import date
from typing import Protocol


class WaitingListPort(Protocol):
    def list_waiting_payment_refs(self, section: int, until: date) -> Iterator[str]:
        """References of the section that wait since `until` or longer, the oldest date first.

        Payments may leave the list while it is read.
        """
        ...
