"""Reading many exceptions at once by their IDs."""

from collections.abc import Collection
from typing import Protocol

from domain.models.stored_exception import StoredException


class ExceptionFinderPort(Protocol):
    def list_exceptions_by_id(self, ids: Collection[str]) -> dict[str, StoredException]:
        """The exceptions with these IDs, as they are now. What is not stored is left out.

        An ID may be named more than once.
        """
        ...
