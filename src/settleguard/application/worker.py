"""Act on messages that hold events.

`handle_message`, `PERMANENT_ERRORS` and `dead_letter_reason` are the rules for one message, for any
consumer to use. `drain` is the loop around them for the local queue.
"""

from collections.abc import Callable
from dataclasses import dataclass

from settleguard.application.codec import from_json
from settleguard.application.ports import FactStore, Ledger, MessageQueue
from settleguard.application.windows import close_window, record_fact
from settleguard.domain.errors import FactConflict, LateFact, PostingConflict, WindowOverflow
from settleguard.domain.events import WindowClosed


class UnreadableMessage(Exception):
    """The body is not a valid message of the kind expected."""


# Trying again cannot help with these, so a consumer should set the message aside. Any other error
# may pass, or is a bug, so the message has to be kept.
PERMANENT_ERRORS = (UnreadableMessage, FactConflict, LateFact, WindowOverflow, PostingConflict)


@dataclass(frozen=True, slots=True)
class DrainReport:
    processed: int
    dead_lettered: int
    # Close events left on the queue, because facts they expect have not arrived.
    waiting: int


def handle_message(body: str, facts: FactStore, close: Callable[[WindowClosed], bool]) -> bool:
    """Act on one event. True when it is done, so the message can be acknowledged.

    `close` acts on a close event, and returns False while facts are missing.

    False for a close event that has to wait for more facts, to be delivered again later.
    Raises one of PERMANENT_ERRORS if the message can never succeed. After any other error it must
    stay unacknowledged; handling it again is safe.
    """
    event = read_body(body, from_json)
    if isinstance(event, WindowClosed):
        return close(event)
    record_fact(facts, event)
    return True


def dead_letter_reason(error: Exception) -> str:
    """Why a message was set aside, as text that any store can hold."""
    cause = error.__cause__ if isinstance(error, UnreadableMessage) else None
    shown = cause or error
    # An error can quote half of a surrogate pair from the body, which has no UTF-8 form.
    return f"{type(shown).__name__}: {shown}".encode(errors="backslashreplace").decode()


def read_body[T](body: str, decode: Callable[[str], T]) -> T:
    """What the body holds, by a decoder of the codec. Raises UnreadableMessage if it cannot."""
    try:
        return decode(body)
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        # Only here: the same errors from a use case are bugs, and must not discard the message.
        raise UnreadableMessage("the body could not be decoded") from error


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

    Stopping when a close event comes round again assumes first-in, first-out delivery: only then
    has everything behind it been tried. A queue that reorders messages needs another loop.

    After an error the message being handled is still in flight. The queue must be reopened before
    it is delivered again.

    `hook` is called with "before_ack" before each acknowledgement, so that tests can stop the
    process there.
    """

    def close(event: WindowClosed) -> bool:
        return close_window(facts, ledger, event, workers)

    processed = dead_lettered = 0
    # The close events requeued since the last message that got anywhere.
    waiting: set[str] = set()
    while (message := queue.receive()) is not None:
        if message.id in waiting:
            # It came round again with nothing done in between, so nothing more can be.
            queue.requeue(message.id)
            break
        try:
            done = handle_message(message.body, facts, close)
        except PERMANENT_ERRORS as error:
            queue.dead_letter(message.id, dead_letter_reason(error))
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
