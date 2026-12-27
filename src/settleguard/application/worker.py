"""Take events off the queue until there is nothing left that can be done."""

from collections.abc import Callable
from dataclasses import dataclass

from settleguard.application.codec import from_json
from settleguard.application.ports import FactStore, Ledger, MessageQueue
from settleguard.application.windows import close_window, record_fact
from settleguard.domain.errors import FactConflict, LateFact, PostingConflict, WindowOverflow
from settleguard.domain.events import WindowClosed

# Trying again cannot help with these. Any other error may pass, so the message is kept.
_PERMANENT = (
    ValueError,
    TypeError,
    KeyError,
    FactConflict,
    LateFact,
    WindowOverflow,
    PostingConflict,
)


@dataclass(frozen=True, slots=True)
class DrainReport:
    processed: int
    dead_lettered: int
    # Close events left on the queue, because facts they expect have not arrived.
    waiting: int


def _no_hook(point: str) -> None:
    pass


def drain(
    queue: MessageQueue,
    facts: FactStore,
    ledger: Ledger,
    workers: int = 8,
    hook: Callable[[str], None] = _no_hook,
) -> DrainReport:
    """Process messages until the queue is empty or only incomplete close events are left.

    `hook` is called with "before_ack" before each acknowledgement, so that tests can stop the
    process there.
    """
    processed = dead_lettered = 0
    # The close events requeued since the last message that got anywhere.
    waiting: set[str] = set()
    while (message := queue.receive()) is not None:
        if message.id in waiting:
            # It came round again with nothing done in between, so nothing more can be.
            queue.requeue(message.id)
            break
        try:
            done = _handle(message.body, facts, ledger, workers)
        except _PERMANENT as error:
            queue.dead_letter(message.id, f"{type(error).__name__}: {error}")
            dead_lettered += 1
            waiting.clear()
            continue
        if done:
            hook("before_ack")
            queue.ack(message.id)
            processed += 1
            waiting.clear()
        else:
            queue.requeue(message.id)
            waiting.add(message.id)
    return DrainReport(processed, dead_lettered, len(waiting))


def _handle(body: str, facts: FactStore, ledger: Ledger, workers: int) -> bool:
    """Act on one event. False for a close event that has to wait for more facts."""
    event = from_json(body)
    if isinstance(event, WindowClosed):
        return close_window(facts, ledger, event, workers)
    record_fact(facts, event)
    return True
