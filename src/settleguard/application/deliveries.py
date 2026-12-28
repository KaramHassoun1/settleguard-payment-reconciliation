"""What happens to one delivered message: it is done, it waits, or it is set aside.

Whatever has to be sent is sent before these functions return, and the caller acknowledges the
message only after that. A stop in between repeats a message and never loses one. An error that
passes through leaves the message unacknowledged.
"""

from collections.abc import Callable
from enum import StrEnum, auto

from settleguard.application.codec import part_from_json
from settleguard.application.messages import REASON as REASON
from settleguard.application.messages import dead_letter
from settleguard.application.ports import FactStore, Ledger, MessageSender, OutgoingMessage
from settleguard.application.windows import post_part
from settleguard.application.worker import (
    PERMANENT_ERRORS,
    dead_letter_reason,
    handle_message,
    read_body,
)
from settleguard.domain.events import WindowClosed

# With the delays of `wait_seconds`, about 24 hours.
MAX_WAITS = 100
# The name of the attribute that counts how often a close event has waited.
WAITS = "waits"

# The longest delay SQS allows.
_MAX_DELAY_SECONDS = 900
_FIRST_DELAY_SECONDS = 30


class Outcome(StrEnum):
    DONE = auto()
    WAITING = auto()
    DEAD_LETTERED = auto()


def wait_seconds(waits: int) -> int:
    """The delay for a close event that has already waited `waits` times."""
    return min(_MAX_DELAY_SECONDS, _FIRST_DELAY_SECONDS * 2**waits)


def deliver_event(
    body: str,
    waits: int,
    facts: FactStore,
    close: Callable[[WindowClosed], bool],
    events: MessageSender,
    dead_letters: MessageSender,
) -> Outcome:
    """Act on a message that holds an event.

    A close event that has to wait is sent to `events` again as a new message, so that waiting does
    not use up the receives that a queue allows for errors.
    """
    try:
        done = handle_message(body, facts, close)
    except PERMANENT_ERRORS as error:
        return _set_aside(dead_letters, body, dead_letter_reason(error))
    if done:
        return Outcome.DONE
    if waits >= MAX_WAITS:
        # Without the count, so that sending it back starts the wait again.
        reason = f"still waiting for facts after {MAX_WAITS} checks over about 24 hours"
        return _set_aside(dead_letters, body, reason)
    events.send([OutgoingMessage(body, wait_seconds(waits), {WAITS: str(waits + 1)})])
    return Outcome.WAITING


def deliver_part(
    body: str, facts: FactStore, ledger: Ledger, dead_letters: MessageSender, workers: int = 8
) -> Outcome:
    """Act on a message that holds a part of a window."""
    try:
        post_part(facts, ledger, read_body(body, part_from_json), workers)
    except PERMANENT_ERRORS as error:
        return _set_aside(dead_letters, body, dead_letter_reason(error))
    return Outcome.DONE


def _set_aside(dead_letters: MessageSender, body: str, reason: str) -> Outcome:
    dead_letters.send([dead_letter(body, reason)])
    return Outcome.DEAD_LETTERED
