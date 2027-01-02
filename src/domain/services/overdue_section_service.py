"""Reports the payments of one section of the waiting list that have waited too long."""

from domain.models.waiting_section import WAITING_DAYS, WaitingSection, calculate_last_overdue_date
from domain.ports.waiting_list_port import WaitingListPort
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.shared.threads import run_for_each


class OverdueSectionService:
    def __init__(
        self,
        waiting_list_port: WaitingListPort,
        overdue_payment_service: OverduePaymentService,
        waiting_days: int = WAITING_DAYS,
        workers: int = 8,
    ) -> None:
        self._waiting_list_port = waiting_list_port
        self._overdue_payment_service = overdue_payment_service
        self._waiting_days = waiting_days
        self._workers = workers

    def flag_section(self, section: WaitingSection) -> None:
        """Flag every payment that is overdue on the day of the section, several at the same time.

        What is flagged leaves the list, so after a stop at any point a second run does the rest.
        """
        until = calculate_last_overdue_date(section.day, self._waiting_days)

        def flag(payment_ref: str) -> None:
            self._overdue_payment_service.flag_payment(payment_ref, until)

        run_for_each(
            flag,
            self._waiting_list_port.list_waiting_payment_refs(section.index, until),
            self._workers,
        )
