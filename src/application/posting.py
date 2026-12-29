"""Matching captures with rows and writing the result, shared by the use cases that post."""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from application.ports import ExceptionWriter, JournalWriter
from domain.events import PaymentCaptured, SettlementRow
from domain.journal import capture_entry, settlement_entry
from domain.matching import match

# Bounds the work that is queued for the threads, and so what is left to cancel after a failure.
_BATCH_SIZE = 1000


def post_matches(
    journal: JournalWriter,
    exceptions: ExceptionWriter,
    captures: list[PaymentCaptured],
    rows: list[SettlementRow],
    workers: int,
) -> None:
    """Match the facts, then post the entries and store the exceptions that result.

    Every write is idempotent, so after a failure at any point it can be run again.
    """
    result = match(captures, rows)
    # Each call finishes before the next starts: a settlement needs its capture to be posted.
    _for_each(journal.post, map(capture_entry, result.postable_captures), workers)
    _for_each(journal.post, map(settlement_entry, result.matches), workers)
    _for_each(exceptions.put_exception, result.exceptions, workers)


def _for_each[T](action: Callable[[T], object], items: Iterable[T], workers: int) -> None:
    """Run the action on every item. The first failure is raised once running actions end."""
    if workers == 1:
        for item in items:
            action(item)
        return
    with ThreadPoolExecutor(workers) as pool:
        for batch in batched(items, _BATCH_SIZE, strict=False):
            # Reading the results is what raises a failure, and it cancels the rest of the batch.
            list(pool.map(action, batch))
