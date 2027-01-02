"""Which exceptions are open and in no case."""

from collections.abc import Iterator
from typing import Protocol


class OpenExceptionPort(Protocol):
    def list_unassigned_exception_ids(self) -> Iterator[str]:
        """The IDs of the exceptions that are open and in no case, in no particular order.

        They are read as they are asked for, and may be closed or put into a case meanwhile. May
        lag behind: one that has just been opened can be missing, and one that has just been closed
        or put into a case can still be there.
        """
        ...
