"""Record facts, and reconcile a window once every fact it expects has arrived.

`close_window` does all of it in one go, for a worker without a time limit. `close_in_parts` freezes
the window and sends one message per part, and `post_part` reconciles one part.
"""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from settleguard.application.codec import part_to_json
from settleguard.application.parts import FACTS_PER_PART, Part, split
from settleguard.application.ports import (
    AddResult,
    Fact,
    FactStore,
    Ledger,
    MessageSender,
    OutgoingMessage,
)
from settleguard.domain.errors import FactConflict, LateFact, WindowOverflow
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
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
    Raises WindowOverflow, with nothing posted, if there are more facts than expected, and
    FactConflict if the window is already closed with other expected counts.
    """
    if not _freeze(facts, event):
        return False
    captures, rows = facts.load(event.window_id)
    _check_frozen((len(captures), len(rows)), event)
    _post(ledger, captures, rows, workers)
    return True


def close_in_parts(
    facts: FactStore,
    parts: MessageSender,
    event: WindowClosed,
    facts_per_part: int = FACTS_PER_PART,
) -> bool:
    """Send a message for every part of a window. False, with nothing sent, while facts are missing.

    Parts that are already posted are not sent, so after a stop at any point it can be run again.
    Raises the same errors as `close_window`, with nothing sent.
    """
    if not _freeze(facts, event):
        return False
    _check_frozen(facts.counts(event.window_id), event)
    posted = facts.posted_parts(event.window_id)
    parts.send(
        [
            OutgoingMessage(part_to_json(part))
            for part in split(event, facts_per_part)
            if part not in posted
        ]
    )
    return True


def post_part(facts: FactStore, ledger: Ledger, part: Part, workers: int = 8) -> None:
    """Reconcile one part of a closed window. Does nothing if the part is recorded as posted.

    Parts can be posted in any order, at the same time, and again after a stop at any point.
    Raises RuntimeError, with nothing posted, if the window is not closed.
    """
    if part in facts.posted_parts(part.window_id):
        return
    if facts.closed_window(part.window_id) is None:
        raise RuntimeError(f"window {part.window_id} is not closed, so its facts can still change")
    captures, rows = facts.load_part(part)
    _post(ledger, captures, rows, workers)
    # Last, so that a part recorded as posted is complete.
    facts.mark_posted(part)


def _freeze(facts: FactStore, event: WindowClosed) -> bool:
    """Close the window. False, with the window still open, while facts are missing."""
    counts = facts.counts(event.window_id)
    if counts != event.expected_counts:
        # First, because a closed window is frozen: waiting for more facts would never end.
        _reject_conflicting_close(facts, event)
        _reject_overflow(counts, event)
        return False
    facts.mark_closed(event)
    return True


def _check_frozen(counts: tuple[int, int], event: WindowClosed) -> None:
    """Check the counts of a frozen window, as a fact may have been accepted before the close."""
    _reject_overflow(counts, event)
    if counts != event.expected_counts:
        raise RuntimeError(
            f"window {event.window_id} lost facts: {counts} left of {event.expected_counts}"
        )


def _post(
    ledger: Ledger, captures: list[PaymentCaptured], rows: list[SettlementRow], workers: int
) -> None:
    result = match_window(captures, rows)
    # Each call finishes before the next starts: a settlement needs its capture to be posted.
    _for_each(ledger.post, map(capture_entry, result.postable_captures), workers)
    _for_each(ledger.post, map(settlement_entry, result.matches), workers)
    _for_each(ledger.put_exception, result.exceptions, workers)


def _reject_conflicting_close(facts: FactStore, event: WindowClosed) -> None:
    closed = facts.closed_window(event.window_id)
    # Another worker may have closed it with the same counts since they were read. That is fine.
    if closed is not None and closed.expected_counts != event.expected_counts:
        raise FactConflict(f"window {event.window_id} is already closed with other counts")


def _reject_overflow(counts: tuple[int, int], event: WindowClosed) -> None:
    captures, rows = counts
    if captures > event.expected_captures or rows > event.expected_rows:
        raise WindowOverflow(
            f"window {event.window_id} holds {counts} captures and rows, "
            f"but expects {event.expected_counts}"
        )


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
