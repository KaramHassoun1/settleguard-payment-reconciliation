"""Storing a notice of the provider."""

from typing import Protocol

from domain.models.events import Notice


class NoticeRecorderPort(Protocol):
    def add_notice(self, notice: Notice) -> bool:
        """Store the notice. True if it is new, False if it is already there.

        Raises FactConflictError if its ID holds other content. A stored notice never changes.
        """
        ...
