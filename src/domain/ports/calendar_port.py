"""The latest day that has started."""

from datetime import date
from typing import Protocol


class CalendarPort(Protocol):
    """The latest day that a day message has brought, in place of a clock."""

    def advance_to_day(self, day: date) -> None:
        """Store the day, unless the same or a later one is stored."""
        ...

    def find_latest_day(self) -> date | None:
        """The latest day, or None if none has started. Sees every day that was stored."""
        ...
