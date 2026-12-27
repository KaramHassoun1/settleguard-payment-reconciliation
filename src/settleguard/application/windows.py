"""Record facts, and reconcile a window once every fact it expects has arrived."""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from settleguard.application.ports import AddResult, Fact, FactStore, Ledger
from settleguard.domain.errors import LateFact, WindowOverflow
from settleguard.domain.events import WindowClosed
from settleguard.domain.journal import capture_entry, settlement_entry
from settleguard.domain.matching import match as match_window

# Bounds the work that is queued for the threads, and so what is left to cancel after a failure.
_BATCH_SIZE = 1000


def record_fact(facts: FactStore, fact: Fact) -> bool:
    """Store a fact. True if it is new, False if it is a redelivery.

    Raises LateFact, leaving nothing stored, for a new fact whose window has closed.
    """
    match facts.add(fact):
        case AddResult.ADDED:
            return True
        case AddResult.EXISTS:
            return False
        case AddResult.WINDOW_CLOSED:
            raise LateFact(f"{fact.event_id} arrived after window {fact.window_id} closed")


def close_window(facts: FactStore, ledger: Ledger, event: WindowClosed, workers: int = 8) -> bool:
    """Reconcile a window. False, with nothing posted, while facts are still missing.

    Every write is idempotent, so after a stop at any point it can be run again to finish.
    Raises WindowOverflow, with nothing posted, if there are more facts than expected.
    """
    if not _is_complete(facts.counts(event.window_id), event):
        return False
    facts.mark_closed(event)

    # The facts are frozen now, but one more may have been accepted between the count and the close.
    captures, rows = facts.load(event.window_id)
    if not _is_complete((len(captures), len(rows)), event):
        return False

    result = match_window(captures, rows)
    # Each call finishes before the next starts: a settlement needs its capture to be posted.
    _for_each(ledger.post, map(capture_entry, result.postable_captures), workers)
    _for_each(ledger.post, map(settlement_entry, result.matches), workers)
    _for_each(ledger.put_exception, result.exceptions, workers)
    return True


def _is_complete(counts: tuple[int, int], event: WindowClosed) -> bool:
    captures, rows = counts
    if captures > event.expected_captures or rows > event.expected_rows:
        raise WindowOverflow(
            f"window {event.window_id} holds {counts} captures and rows, "
            f"but expects {(event.expected_captures, event.expected_rows)}"
        )
    return counts == (event.expected_captures, event.expected_rows)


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
