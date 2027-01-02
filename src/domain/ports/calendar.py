"""The day that it is, as the messages say."""

from datetime import date
from typing import Protocol


class Calendar(Protocol):
    """The latest day that a day message has brought, in place of a clock."""

    def advance(self, day: date) -> None:
        """Store the day, unless the same or a later one is stored."""
        ...

    def latest(self) -> date | None:
        """The latest day, or None if none has started. Sees every `advance` that has returned."""
        ...
