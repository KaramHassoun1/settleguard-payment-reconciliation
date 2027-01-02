"""Posts the facts of a window, or of a part of it. Shared by the use cases that close one."""

from collections.abc import Iterable, Mapping
from datetime import date

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.payment_match import PaymentFacts, group_facts_by_payment
from domain.models.payment_ref import is_valid_ref
from domain.models.waiting_section import WAITING_DAYS, calculate_last_overdue_date
from domain.ports.calendar_port import CalendarPort
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.payment_reconciliation_service import PaymentReconciliationService
from domain.services.shared.threads import run_for_each


class FactPostingService:
    def __init__(
        self,
        payment_reconciliation_service: PaymentReconciliationService,
        overdue_payment_service: OverduePaymentService,
        calendar_port: CalendarPort,
        waiting_days: int = WAITING_DAYS,
        workers: int = 8,
    ) -> None:
        self._payment_reconciliation_service = payment_reconciliation_service
        self._overdue_payment_service = overdue_payment_service
        self._calendar_port = calendar_port
        self._waiting_days = waiting_days
        self._workers = workers

    def post_facts(
        self,
        captures: Iterable[PaymentCapturedEvent],
        rows: Iterable[SettlementRow],
        window_date: date,
    ) -> None:
        """Reconcile every payment that the facts name, several at the same time. Then flag those
        that are overdue already, because their window comes late.

        The facts of a payment must all be there. After a failure at any point it can be run again.
        """
        payments = group_facts_by_payment(captures, rows)

        def reconcile(facts: PaymentFacts) -> None:
            self._payment_reconciliation_service.reconcile_payment(facts, window_date)

        run_for_each(reconcile, _tasks(payments), self._workers)
        self._flag_overdue(payments, window_date)

    def _flag_overdue(self, payments: Mapping[str, PaymentFacts], window_date: date) -> None:
        # Read only now that the payments are on the waiting list. A day message stores its day
        # first and then reads the list. So at least one of the two sees the other, and no payment
        # is missed. With the day read earlier, both could miss one.
        today = self._calendar_port.find_latest_day()
        if today is None:
            return
        until = calculate_last_overdue_date(today, self._waiting_days)
        if window_date > until:
            return

        def flag(payment_ref: str) -> None:
            self._overdue_payment_service.flag_payment(payment_ref, until)

        without_row = (ref for ref, facts in payments.items() if not facts.rows)
        run_for_each(flag, without_row, self._workers)


def _tasks(payments: Mapping[str, PaymentFacts]) -> list[PaymentFacts]:
    """The facts of each payment together, and each row with a garbled reference by itself.

    Garbled rows belong to no payment, so they need no order. A file can hold thousands with the
    same text, such as an empty one, which one thread would take too long for.

    Those with the fewest facts come first. A batch of tasks ends before the next one starts, so a
    payment with very many rows would hold up others, which would stay unposted if the time ran out.
    """
    tasks: list[PaymentFacts] = []
    for payment_ref, facts in payments.items():
        if is_valid_ref(payment_ref):
            tasks.append(facts)
        else:
            tasks.extend(PaymentFacts([], [row]) for row in facts.rows)
    return sorted(tasks, key=lambda facts: len(facts.captures) + len(facts.rows))
