"""Reading the notices of the provider."""

from datetime import date
from typing import Protocol

from domain.models.events import Notice


class NoticeReaderPort(Protocol):
    def find_notice(self, notice_id: str) -> Notice | None:
        """The notice with this ID, or None if there is none."""
        ...

    def list_newest_notices(
        self, first: date | None, last: date | None, limit: int
    ) -> list[Notice]:
        """Up to `limit` notices from `first` to `last`, both included. None leaves that end open.

        The limit is at least 1. The newest day comes first, and within a day the lowest ID.
        """
        ...
