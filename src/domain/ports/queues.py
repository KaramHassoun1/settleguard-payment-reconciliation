"""Sending messages to a queue, and taking them from one."""

from collections.abc import Iterable
from typing import Protocol

from domain.models.messages import Message, OutgoingMessage


class MessageSender(Protocol):
    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        """Send the messages, in no particular order. Nothing to send is not an error.

        Raises if any of them could not be sent. Others may have been sent.
        """
        ...


class MessageQueue(Protocol):
    """At-least-once delivery. A received message is in flight until it is released.

    ack, requeue and dead_letter release it. A message that is never released, because the
    consumer stopped, is delivered again.
    """

    def receive(self) -> Message | None:
        """The front message that is not in flight, or None if there is none."""
        ...

    def ack(self, id: str) -> None:
        """Remove the message for good."""
        ...

    def requeue(self, id: str) -> None:
        """Move the message to the back, to be received again."""
        ...

    def dead_letter(self, id: str, error: str) -> None:
        """Set the message aside with the reason, never to be delivered again."""
        ...
