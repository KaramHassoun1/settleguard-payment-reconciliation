"""Opening and closing exceptions, finding them, and putting them into cases."""

from collections.abc import Collection, Iterator
from typing import Protocol

from domain.models.matching import ReconException
from domain.models.payments import Closing
from domain.models.stored_exceptions import StoredException


class ExceptionWriter(Protocol):
    def open(self, e: ReconException) -> None:
        """Store the exception, unless it is already there, open or closed."""
        ...

    def close(self, closing: Closing) -> None:
        """Store the exception as closed, whether or not it is there. Final."""
        ...


class OpenExceptions(Protocol):
    def unassigned(self) -> Iterator[str]:
        """The IDs of the exceptions that are open and in no case, in no particular order.

        They are read as they are asked for, and may be closed or put into a case meanwhile. May
        lag behind: one that has just been opened can be missing, and one that has just been closed
        or put into a case can still be there.
        """
        ...


class ExceptionFinder(Protocol):
    def exceptions_of(self, ids: Collection[str]) -> dict[str, StoredException]:
        """The exceptions with these IDs, as they are now. What is not stored is left out.

        An ID may be named more than once.
        """
        ...


class CaseMarks(Protocol):
    """Puts an open exception into one case at most, by the number of the case."""

    def assign(self, exception_id: str, case: int) -> bool:
        """True if the exception is in this case now, so again gives True.

        False, and nothing is written, if it is in another case, closed or not stored.
        """
        ...

    def release(self, exception_id: str, case: int) -> None:
        """Take the exception out of this case.

        Changes nothing if it is in another case or in none, closed or not stored.
        """
        ...
