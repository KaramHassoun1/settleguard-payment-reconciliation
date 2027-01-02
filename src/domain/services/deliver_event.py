"""Decides what becomes of a delivered event: it is done, it waits, or it is set aside."""

from domain.models.messages import OutgoingMessage, dead_letter
from domain.ports.queues import MessageSender
from domain.services.handle_event import HandleEvent
from domain.services.shared.deliveries import PERMANENT_ERRORS, Outcome, dead_letter_reason

# With the delays of `wait_seconds`, about 24 hours.
MAX_WAITS = 100
# The name of the attribute that counts how often a close event has waited.
WAITS = "waits"

# The longest time between two looks at a window, so that one whose last fact arrives after hours is
# still closed soon. A rule of ours: with MAX_WAITS it gives the "about 24 hours" in the dead
# letter, so they change together.
_LONGEST_WAIT_SECONDS = 900
_FIRST_WAIT_SECONDS = 30


def wait_seconds(waits: int) -> int:
    """The delay for a close event that has already waited `waits` times."""
    return min(_LONGEST_WAIT_SECONDS, _FIRST_WAIT_SECONDS * 2**waits)


class DeliverEvent:
    def __init__(
        self, handle_event: HandleEvent, events: MessageSender, dead_letters: MessageSender
    ) -> None:
        self._handle_event = handle_event
        self._events = events
        self._dead_letters = dead_letters

    def __call__(self, body: str, waits: int) -> Outcome:
        """Act on a message that holds an event and has already waited `waits` times.

        A close event that has to wait is sent to `events` again as a new message, so that waiting
        does not use up the receives that a queue allows for errors. Whatever has to be sent is sent
        before this returns, because the caller then acknowledges the message.
        """
        try:
            done = self._handle_event(body)
        except PERMANENT_ERRORS as error:
            return self._set_aside(body, dead_letter_reason(error))
        if done:
            return Outcome.DONE
        if waits >= MAX_WAITS:
            # Without the count, so that sending it back starts the wait again.
            reason = f"still waiting for facts after {MAX_WAITS} checks over about 24 hours"
            return self._set_aside(body, reason)
        self._events.send([OutgoingMessage(body, wait_seconds(waits), {WAITS: str(waits + 1)})])
        return Outcome.WAITING

    def _set_aside(self, body: str, reason: str) -> Outcome:
        self._dead_letters.send([dead_letter(body, reason)])
        return Outcome.DEAD_LETTERED
