"""The list of payments that wait for their payout, and how long they may be on it."""

from dataclasses import dataclass
from datetime import date, timedelta

from domain.models.events import EARLIEST_DATE
from domain.models.window_part import BUCKETS, calculate_bucket

# Calendar days from the date of its window until a payment without a row is overdue.
WAITING_DAYS = 7
# Our own limit. A payment without a payout for a year is lost and not late, so a larger number is
# taken for a mistake.
_MAX_WAITING_DAYS = 365

# The list is split by payment reference, so that several workers can go through it at once.
SECTIONS = 16


@dataclass(frozen=True, slots=True)
class WaitingSection:
    """One section of the list, to be read for the day that has started."""

    day: date
    index: int

    def __post_init__(self) -> None:
        # A section comes from a queue, so the types are checked too, as those of a part are.
        # datetime is a subclass of date, but has a time of day.
        if type(self.day) is not date:
            raise TypeError(f"day must be a date, not {type(self.day).__name__}")
        # As in an event. It also leaves room to count the waiting days back.
        if self.day < EARLIEST_DATE:
            raise ValueError(f"day is before {EARLIEST_DATE}: {self.day}")
        # bool is a subclass of int, but True is not the number of a section.
        if not isinstance(self.index, int) or isinstance(self.index, bool):
            raise TypeError(f"index must be an int, not {type(self.index).__name__}")
        if not 0 <= self.index < SECTIONS:
            raise ValueError(f"index must be between 0 and {SECTIONS - 1}: {self.index}")


def calculate_section(payment_ref: str) -> int:
    """From 0 to 15. The same for every worker and version, because the list is stored that way."""
    return calculate_bucket(payment_ref) * SECTIONS // BUCKETS


def calculate_last_overdue_date(today: date, waiting_days: int) -> date:
    """The payments of a window with this date, or an earlier one, have waited long enough."""
    return today - timedelta(days=waiting_days)


def require_waiting_days(waiting_days: int) -> None:
    if not 1 <= waiting_days <= _MAX_WAITING_DAYS:
        raise ValueError(f"waiting_days must be between 1 and {_MAX_WAITING_DAYS}: {waiting_days}")
