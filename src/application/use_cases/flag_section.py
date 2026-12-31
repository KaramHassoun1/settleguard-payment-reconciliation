"""Reports the payments of one section of the waiting list that have waited too long."""

from application.ports import WaitingList
from application.threads import for_each
from application.use_cases.flag_payment import FlagPayment
from application.waiting import WAITING_DAYS, Section, last_overdue_date


class FlagSection:
    def __init__(
        self,
        waiting: WaitingList,
        flag: FlagPayment,
        waiting_days: int = WAITING_DAYS,
        workers: int = 8,
    ) -> None:
        self._waiting = waiting
        self._flag = flag
        self._waiting_days = waiting_days
        self._workers = workers

    def __call__(self, section: Section) -> None:
        """Flag every payment that is overdue on the day of the section, several at the same time.

        What is flagged leaves the list, so after a stop at any point a second run does the rest.
        """
        until = last_overdue_date(section.day, self._waiting_days)

        def flag(payment_ref: str) -> None:
            self._flag(payment_ref, until)

        for_each(flag, self._waiting.waiting_since(section.index, until), self._workers)
