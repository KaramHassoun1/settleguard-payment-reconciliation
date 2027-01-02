"""Storing the notices of the provider, and reading them back."""

from datetime import date
from typing import Protocol

from domain.models.events import Notice


class NoticeRecorder(Protocol):
    def add(self, notice: Notice) -> bool:
        """Store the notice. True if it is new, False if it is already there.

        Raises FactConflict if its ID holds other content. A stored notice never changes.
        """
        ...


class NoticeReader(Protocol):
    def notice(self, notice_id: str) -> Notice | None:
        """The notice with this ID, or None if there is none."""
        ...

    def newest(self, first: date | None, last: date | None, limit: int) -> list[Notice]:
        """Up to `limit` notices from `first` to `last`, both included. None leaves that end open.

        The limit is at least 1. The newest day comes first, and within a day the lowest ID.
        """
        ...
