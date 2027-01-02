"""Which parts of a window are posted."""

from typing import Protocol

from domain.models.window_part import WindowPart


class WindowPartProgressPort(Protocol):
    def mark_part_posted(self, part: WindowPart) -> None:
        """Record that everything in the part is in the ledger. Again changes nothing."""
        ...

    def list_posted_parts(self, window_id: str) -> set[WindowPart]:
        """The parts of the window recorded so far, whatever number of parts each is one of."""
        ...
