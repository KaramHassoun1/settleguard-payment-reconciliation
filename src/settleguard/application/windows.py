"""Record facts, and reconcile a window once every fact it expects has arrived."""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from settleguard.application.ports import Fact, FactStore, Ledger
from settleguard.domain.errors import LateFact, WindowOverflow
from settleguard.domain.events import WindowClosed
from settleguard.domain.journal import capture_entry, settlement_entry
from settleguard.domain.matching import match

# Bounds the work that is queued for the threads, and so what is left to cancel after a failure.
_BATCH_SIZE = 1000


def record_fact(facts: FactStore, fact: Fact) -> bool:
    """Store a fact. True if it is new, False if it is a redelivery.

    Raises LateFact, leaving nothing stored, for a new fact whose window has closed.
    """
    if facts.closed_window(fact.window_id) is not None:
        if facts.contains(fact):
            return False
        raise _late(fact)
    if not facts.add(fact):
        return False

    # The window may have closed since the first check. Then the fact was either counted by the
    # close, or it is one too many. Left in place, it would stop a rerun of the close.
    closed = facts.closed_window(fact.window_id)
    if closed is not None and _exceeds(facts.counts(fact.window_id), closed):
        facts.remove(fact)
        raise _late(fact)
    return True


def close_window(facts: FactStore, ledger: Ledger, event: WindowClosed, workers: int = 8) -> bool:
    """Reconcile a window. False, with nothing posted, while facts are still missing.

    Every write is idempotent, so after a stop at any point it can be run again to finish.
    Raises WindowOverflow, with nothing posted, if there are more facts than expected.
    """
    if not _is_complete(facts.counts(event.window_id), event):
        return False
    facts.mark_closed(event)

    # Checked again on the facts that will be used, as one may have arrived during the close.
    captures, rows = facts.load(event.window_id)
    if not _is_complete((len(captures), len(rows)), event):
        return False

    result = match(captures, rows)
    # Each call finishes before the next starts: a settlement needs its capture to be posted.
    _for_each(ledger.post, map(capture_entry, result.postable_captures), workers)
    _for_each(ledger.post, map(settlement_entry, result.matches), workers)
    _for_each(ledger.put_exception, result.exceptions, workers)
    return True


def _is_complete(counts: tuple[int, int], event: WindowClosed) -> bool:
    if _exceeds(counts, event):
        raise WindowOverflow(
            f"window {event.window_id} holds {counts} captures and rows, "
            f"but expects {(event.expected_captures, event.expected_rows)}"
        )
    return counts == (event.expected_captures, event.expected_rows)


def _exceeds(counts: tuple[int, int], event: WindowClosed) -> bool:
    captures, rows = counts
    return captures > event.expected_captures or rows > event.expected_rows


def _late(fact: Fact) -> LateFact:
    return LateFact(f"{fact.event_id} arrived after window {fact.window_id} closed")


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
