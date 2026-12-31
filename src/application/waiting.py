"""The list of payments that wait for their payout, and how long they may be on it."""

from dataclasses import dataclass
from datetime import date, timedelta

from application.parts import BUCKETS, bucket_of

# Calendar days from the date of its window until a payment without a row is overdue.
WAITING_DAYS = 7
# Our own limit. A payment without a payout for a year is lost and not late, so a larger number is
# taken for a mistake.
_MAX_WAITING_DAYS = 365

# The list is split by payment reference, so that several workers can go through it at once.
SECTIONS = 16


@dataclass(frozen=True, slots=True)
class Section:
    """One section of the list, to be read for the day that has started."""

    day: date
    index: int

    def __post_init__(self) -> None:
        if not 0 <= self.index < SECTIONS:
            raise ValueError(f"index must be between 0 and {SECTIONS - 1}: {self.index}")


def section_of(payment_ref: str) -> int:
    """From 0 to 15. The same for every worker and version, because the list is stored that way."""
    return bucket_of(payment_ref) * SECTIONS // BUCKETS


def last_overdue_date(today: date, waiting_days: int) -> date:
    """The payments of a window with this date, or an earlier one, have waited long enough."""
    return today - timedelta(days=waiting_days)


def require_waiting_days(waiting_days: int) -> None:
    if not 1 <= waiting_days <= _MAX_WAITING_DAYS:
        raise ValueError(f"waiting_days must be between 1 and {_MAX_WAITING_DAYS}: {waiting_days}")
