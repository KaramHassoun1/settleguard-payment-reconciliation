from collections.abc import Iterable, Iterator

import pytest

from domain.models.message import OutgoingMessage, can_carry
from domain.ports.file_reader_port import FileReaderPort
from domain.ports.message_sender_port import MessageSenderPort
from domain.services.file_splitting_service import FileSplitReport, FileSplittingService
from tests.fakes import MessageInMemoryAdapter


class Files(FileReaderPort):
    """Holds one file, counting the lines that were read."""

    def __init__(self, content: bytes) -> None:
        self.read = 0
        self._lines = content.split(b"\n")
        if self._lines[-1] == b"":
            del self._lines[-1]

    def list_file_lines(self, name: str) -> Iterator[bytes]:
        for line in self._lines:
            self.read += 1
            yield line


def split(content: bytes) -> tuple[FileSplitReport, list[str], list[OutgoingMessage]]:
    events, dead_letters = MessageInMemoryAdapter(), MessageInMemoryAdapter()
    report = FileSplittingService(Files(content), events, dead_letters).split_file(
        "inbox/day.jsonl"
    )
    return report, [message.body for message in events.messages], dead_letters.messages


def test_a_file_written_on_windows_is_read_whole() -> None:
    report, bodies, dead = split(b"\xef\xbb\xbf{a}\r\n\r\n{b}")

    assert report == FileSplitReport(sent=2, refused=0)
    assert bodies == ["{a}", "{b}"]
    assert dead == []


def test_an_empty_file_sends_nothing() -> None:
    assert split(b"") == (FileSplitReport(0, 0), [], [])


def test_blank_lines_are_skipped() -> None:
    assert split(b"\n  \n\t\r\n{a}\n\n") == (FileSplitReport(1, 0), ["{a}"], [])


def test_only_the_first_line_loses_a_byte_order_mark() -> None:
    _, bodies, _ = split(b"{a}\n\xef\xbb\xbf{b}\n")

    assert bodies == ["{a}", "\ufeff{b}"]


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        (b"{\xff}", "not valid UTF-8"),
        (b"\xed\xa0\x80", "not valid UTF-8"),
        (b"x" * 1_000_001, "longer than 1000000 bytes"),
        (b"x" * 3_000_000, "longer than 1000000 bytes"),
        (b"{\x00}", "holds characters that a queue cannot carry"),
    ],
    ids=["byte", "surrogate", "just too long", "far too long", "control character"],
)
def test_a_bad_line_is_set_aside_with_its_file_and_line_number(line: bytes, reason: str) -> None:
    report, bodies, dead = split(b"{a}\n\n" + line + b"\r\n{b}\n")

    assert report == FileSplitReport(sent=2, refused=1)
    assert bodies == ["{a}", "{b}"]
    [letter] = dead
    assert letter.attributes == {"reason": reason, "file": "inbox/day.jsonl", "line": "3"}
    assert letter.body
    assert can_carry(letter.body)


def test_a_line_of_exactly_the_longest_length_is_sent() -> None:
    report, _, _ = split(b"x" * 1_000_000 + b"\r\n")

    assert report == FileSplitReport(sent=1, refused=0)


def test_a_file_of_2_500_lines_is_sent_in_groups() -> None:
    files = Files(b"".join(b"%d\n" % number for number in range(2500)))
    ahead: list[int] = []
    bodies: list[str] = []

    class Watching(MessageSenderPort):
        def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
            ahead.append(files.read - len(bodies))
            bodies.extend(message.body for message in messages)

    report = FileSplittingService(files, Watching(), MessageInMemoryAdapter()).split_file(
        "inbox/day.jsonl"
    )

    assert report == FileSplitReport(sent=2500, refused=0)
    assert bodies == [str(number) for number in range(2500)]
    assert ahead == [1000, 1000, 500]


def test_a_failed_send_stops_the_file() -> None:
    files = Files(b"{a}\n" * 2500)

    class Failing(MessageSenderPort):
        def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
            raise ConnectionError("queue unreachable")

    with pytest.raises(ConnectionError):
        FileSplittingService(files, Failing(), MessageInMemoryAdapter()).split_file(
            "inbox/day.jsonl"
        )

    assert files.read == 1000
