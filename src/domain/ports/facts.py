"""Storing the facts of windows, and reading them back."""

from collections.abc import Collection
from typing import Protocol

from domain.models.events import Evidence, PaymentCaptured, SettlementRow, WindowClosed
from domain.models.facts import AddResult, Fact
from domain.models.parts import Part


class FactRecorder(Protocol):
    """Takes facts into their windows. What a late or an extra fact means is decided by the
    use cases.

    An event ID is unique within its window, across captures and rows. A stored fact is never
    removed.
    """

    def add(self, fact: Fact) -> AddResult:
        """Store the fact if its window is open, as one atomic step.

        A fact that is already there gives EXISTS, whether or not the window has closed.
        Raises FactConflict if its ID holds other content.
        """
        ...


class WindowState(Protocol):
    """How full each window is, and whether it is closed.

    Closing a window freezes its facts.
    """

    def counts(self, window_id: str) -> tuple[int, int]:
        """How many captures and how many rows the window holds."""
        ...

    def closed_window(self, window_id: str) -> WindowClosed | None:
        """The event that closed the window, or None while it is open."""
        ...

    def mark_closed(self, event: WindowClosed) -> None:
        """Close the window, so that no fact can be added. Closing it again changes nothing.

        Raises FactConflict if it was closed with other expected counts or another date.
        """
        ...


class FactReader(Protocol):
    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """Every capture and every row of the window, in no particular order."""
        ...

    def load_part(self, part: Part) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """The captures and rows whose payment reference the part holds, in no particular order."""
        ...


class FactFinder(Protocol):
    def facts_of(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        """The facts that the evidence names, from any window. What is not stored is left out."""
        ...


class PartProgress(Protocol):
    def mark_posted(self, part: Part) -> None:
        """Record that everything in the part is in the ledger. Again changes nothing."""
        ...

    def posted_parts(self, window_id: str) -> set[Part]:
        """The parts of the window recorded so far, whatever number of parts each is one of."""
        ...
