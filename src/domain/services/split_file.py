"""Turns a file into one message per line, without looking at what a line says."""

from dataclasses import dataclass
from itertools import batched

from domain.models.messages import MAX_BODY_BYTES, OutgoingMessage, can_carry, dead_letter
from domain.ports.files import FileStore
from domain.ports.queues import MessageSender

_LINES_PER_GROUP = 1_000
_BYTE_ORDER_MARK = b"\xef\xbb\xbf"


@dataclass(frozen=True, slots=True)
class SplitReport:
    sent: int
    refused: int


class SplitFile:
    def __init__(
        self, files: FileStore, events: MessageSender, dead_letters: MessageSender
    ) -> None:
        self._files = files
        self._events = events
        self._dead_letters = dead_letters

    def __call__(self, name: str) -> SplitReport:
        """Send every line of the file that is not blank, as an event or as a dead letter.

        Raises if anything could not be sent. Splitting the file again repeats messages.
        """
        sent = refused = 0
        for group in batched(
            enumerate(self._files.lines(name), start=1), _LINES_PER_GROUP, strict=False
        ):
            messages: list[OutgoingMessage] = []
            set_aside: list[OutgoingMessage] = []
            for number, line in group:
                if number == 1:
                    line = line.removeprefix(_BYTE_ORDER_MARK)
                line = line.removesuffix(b"\r")
                if not line.strip():
                    continue
                try:
                    body = line.decode()
                except UnicodeDecodeError:
                    body = line.decode(errors="backslashreplace")
                    reason = "not valid UTF-8"
                else:
                    if can_carry(body):
                        messages.append(OutgoingMessage(body))
                        continue
                    if len(line) > MAX_BODY_BYTES:
                        reason = f"longer than {MAX_BODY_BYTES} bytes"
                    else:
                        reason = "holds characters that a queue cannot carry"
                set_aside.append(dead_letter(body, reason, file=name, line=str(number)))
            self._events.send(messages)
            self._dead_letters.send(set_aside)
            sent += len(messages)
            refused += len(set_aside)
        return SplitReport(sent, refused)
