"""Turns a file into one message per line, without looking at what a line says."""

from dataclasses import dataclass
from itertools import batched

from domain.models.message import MAX_BODY_BYTES, OutgoingMessage, build_dead_letter, can_carry
from domain.ports.file_reader_port import FileReaderPort
from domain.ports.message_sender_port import MessageSenderPort

_LINES_PER_GROUP = 1_000
_BYTE_ORDER_MARK = b"\xef\xbb\xbf"


@dataclass(frozen=True, slots=True)
class FileSplitReport:
    sent: int
    refused: int


class FileSplittingService:
    def __init__(
        self,
        file_reader_port: FileReaderPort,
        event_sender_port: MessageSenderPort,
        dead_letter_sender_port: MessageSenderPort,
    ) -> None:
        self._file_reader_port = file_reader_port
        self._event_sender_port = event_sender_port
        self._dead_letter_sender_port = dead_letter_sender_port

    def split_file(self, name: str) -> FileSplitReport:
        """Send every line of the file that is not blank, as an event or as a dead letter.

        Raises if anything could not be sent. Splitting the file again repeats messages.
        """
        sent = refused = 0
        for group in batched(
            enumerate(self._file_reader_port.list_file_lines(name), start=1),
            _LINES_PER_GROUP,
            strict=False,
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
                set_aside.append(build_dead_letter(body, reason, file=name, line=str(number)))
            self._event_sender_port.send_messages(messages)
            self._dead_letter_sender_port.send_messages(set_aside)
            sent += len(messages)
            refused += len(set_aside)
        return FileSplitReport(sent, refused)
