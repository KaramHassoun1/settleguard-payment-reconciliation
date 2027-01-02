"""Receiving messages from one queue, and releasing them."""

from typing import Protocol

from domain.models.message import ReceivedMessage


class MessageQueuePort(Protocol):
    """At-least-once delivery. A received message is in flight until it is released.

    Acknowledging it, requeueing it and setting it aside release it. A message that is never
    released, because the consumer stopped, is delivered again.
    """

    def receive_message(self) -> ReceivedMessage | None:
        """The front message that is not in flight, or None if there is none."""
        ...

    def acknowledge_message(self, id: str) -> None:
        """Remove the message for good."""
        ...

    def requeue_message(self, id: str) -> None:
        """Move the message to the back, to be received again."""
        ...

    def set_message_aside(self, id: str, error: str) -> None:
        """Set the message aside with the reason, never to be delivered again."""
        ...
