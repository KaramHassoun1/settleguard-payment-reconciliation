"""Putting an open exception into a case, and taking it out."""

from typing import Protocol


class CaseAssignmentPort(Protocol):
    """Puts an open exception into one case at most, by the number of the case."""

    def assign_exception_to_case(self, exception_id: str, case: int) -> bool:
        """True if the exception is in this case now, so again gives True.

        False, and nothing is written, if it is in another case, closed or not stored.
        """
        ...

    def release_exception_from_case(self, exception_id: str, case: int) -> None:
        """Take the exception out of this case.

        Changes nothing if it is in another case or in none, closed or not stored.
        """
        ...
