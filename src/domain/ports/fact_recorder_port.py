"""Taking facts into their windows."""

from typing import Protocol

from domain.models.fact import Fact, FactAddResult


class FactRecorderPort(Protocol):
    """Takes facts into their windows. What a late or an extra fact means is decided by the
    use cases.

    An event ID is unique within its window, across captures and rows. A stored fact is never
    removed.
    """

    def add_fact(self, fact: Fact) -> FactAddResult:
        """Store the fact if its window is open, as one atomic step.

        A fact that is already there gives EXISTS, whether or not the window has closed.
        Raises FactConflictError if its ID holds other content.
        """
        ...
