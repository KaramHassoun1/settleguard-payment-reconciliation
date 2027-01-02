"""Decides what becomes of a delivered event: it is done, it waits, or it is set aside."""

from domain.models.message import OutgoingMessage, build_dead_letter
from domain.ports.message_sender_port import MessageSenderPort
from domain.services.event_handling_service import EventHandlingService
from domain.services.shared.deliveries import (
    PERMANENT_ERRORS,
    DeliveryOutcome,
    describe_dead_letter,
)

# With the delays of `calculate_wait_seconds`, about 24 hours.
MAX_WAITS = 100
# The name of the attribute that counts how often a close event has waited.
WAITS = "waits"

# The longest time between two looks at a window, so that one whose last fact arrives after hours is
# still closed soon. A rule of ours: with MAX_WAITS it gives the "about 24 hours" in the dead
# letter, so they change together.
_LONGEST_WAIT_SECONDS = 900
_FIRST_WAIT_SECONDS = 30


def calculate_wait_seconds(waits: int) -> int:
    """The delay for a close event that has already waited `waits` times."""
    return min(_LONGEST_WAIT_SECONDS, _FIRST_WAIT_SECONDS * 2**waits)


class EventDeliveryService:
    def __init__(
        self,
        event_handling_service: EventHandlingService,
        event_sender_port: MessageSenderPort,
        dead_letter_sender_port: MessageSenderPort,
    ) -> None:
        self._event_handling_service = event_handling_service
        self._event_sender_port = event_sender_port
        self._dead_letter_sender_port = dead_letter_sender_port

    def deliver_event(self, body: str, waits: int) -> DeliveryOutcome:
        """Act on a message that holds an event and has already waited `waits` times.

        A close event that has to wait is sent to `event_sender_port` again as a new message, so
        that waiting does not use up the receives that a queue allows for errors. Whatever has to be
        sent is sent before this returns, because the caller then acknowledges the message.
        """
        try:
            done = self._event_handling_service.handle_event(body)
        except PERMANENT_ERRORS as error:
            return self._set_aside(body, describe_dead_letter(error))
        if done:
            return DeliveryOutcome.DONE
        if waits >= MAX_WAITS:
            # Without the count, so that sending it back starts the wait again.
            reason = f"still waiting for facts after {MAX_WAITS} checks over about 24 hours"
            return self._set_aside(body, reason)
        self._event_sender_port.send_messages(
            [OutgoingMessage(body, calculate_wait_seconds(waits), {WAITS: str(waits + 1)})]
        )
        return DeliveryOutcome.WAITING

    def _set_aside(self, body: str, reason: str) -> DeliveryOutcome:
        self._dead_letter_sender_port.send_messages([build_dead_letter(body, reason)])
        return DeliveryOutcome.DEAD_LETTERED
