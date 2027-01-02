"""Sending messages to one queue."""

from collections.abc import Iterable
from typing import Protocol

from domain.models.message import OutgoingMessage


class MessageSenderPort(Protocol):
    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        """Send the messages, in no particular order. Nothing to send is not an error.

        Raises if any of them could not be sent. Others may have been sent.
        """
        ...
