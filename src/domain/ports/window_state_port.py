"""How full a window is, and closing it."""

from typing import Protocol

from domain.models.events import WindowClosedEvent


class WindowStatePort(Protocol):
    """How full each window is, and whether it is closed.

    Closing a window freezes its facts.
    """

    def get_fact_counts(self, window_id: str) -> tuple[int, int]:
        """How many captures and how many rows the window holds."""
        ...

    def find_window_closed_event(self, window_id: str) -> WindowClosedEvent | None:
        """The event that closed the window, or None while it is open."""
        ...

    def mark_window_closed(self, event: WindowClosedEvent) -> None:
        """Close the window, so that no fact can be added. Closing it again changes nothing.

        Raises FactConflictError if it was closed with other expected counts or another date.
        """
        ...
