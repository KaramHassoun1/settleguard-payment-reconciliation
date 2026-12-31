"""Posts the facts of a window, or of a part of it. Shared by the use cases that close one."""

from collections.abc import Iterable, Iterator
from datetime import date

from application.threads import for_each
from application.use_cases.reconcile_payment import ReconcilePayment
from domain.events import PaymentCaptured, SettlementRow
from domain.matching import PaymentFacts, by_payment
from domain.refs import is_valid_ref


class PostFacts:
    def __init__(self, reconcile: ReconcilePayment, workers: int = 8) -> None:
        self._reconcile = reconcile
        self._workers = workers

    def __call__(
        self,
        captures: Iterable[PaymentCaptured],
        rows: Iterable[SettlementRow],
        window_date: date,
    ) -> None:
        """Reconcile every payment that the facts name, several at the same time.

        The facts of a payment must all be there. After a failure at any point it can be run again.
        """

        def reconcile(facts: PaymentFacts) -> None:
            self._reconcile(facts, window_date)

        for_each(reconcile, _tasks(captures, rows), self._workers)


def _tasks(
    captures: Iterable[PaymentCaptured], rows: Iterable[SettlementRow]
) -> Iterator[PaymentFacts]:
    """The facts of each payment together, and each row with a garbled reference by itself.

    Garbled rows belong to no payment, so they need no order. A file can hold thousands with the
    same text, such as an empty one, which one thread would take too long for.
    """
    for payment_ref, facts in by_payment(captures, rows).items():
        if is_valid_ref(payment_ref):
            yield facts
        else:
            yield from (PaymentFacts([], [row]) for row in facts.rows)
