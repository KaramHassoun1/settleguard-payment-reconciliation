"""What the use cases need from the outside world."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum, auto
from typing import Protocol

from application.parts import Part
from domain.events import PaymentCaptured, SettlementRow, WindowClosed
from domain.journal import Entry
from domain.matching import ReconException

Fact = PaymentCaptured | SettlementRow


class PostResult(StrEnum):
    POSTED = auto()
    ALREADY_POSTED = auto()


class AddResult(StrEnum):
    ADDED = auto()
    EXISTS = auto()
    WINDOW_CLOSED = auto()


class FactRecorder(Protocol):
    """Takes facts into their windows. What a late or an extra fact means is decided by the
    use cases.

    An event ID is unique within its window, across captures and rows. A stored fact is never
    removed.
    """

    def add(self, fact: Fact) -> AddResult:
        """Store the fact if its window is open, as one atomic step.

        A fact that is already there gives EXISTS, whether or not the window has closed.
        Raises FactConflict if its ID holds other content.
        """
        ...


class WindowState(Protocol):
    """How full each window is, and whether it is closed.

    Closing a window freezes its facts.
    """

    def counts(self, window_id: str) -> tuple[int, int]:
        """How many captures and how many rows the window holds."""
        ...

    def closed_window(self, window_id: str) -> WindowClosed | None:
        """The event that closed the window, or None while it is open."""
        ...

    def mark_closed(self, event: WindowClosed) -> None:
        """Close the window, so that no fact can be added. Closing it again changes nothing.

        Raises FactConflict if it was closed with other expected counts.
        """
        ...


class FactReader(Protocol):
    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """Every capture and every row of the window, in no particular order."""
        ...

    def load_part(self, part: Part) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """The captures and rows whose payment reference the part holds, in no particular order."""
        ...


class PartProgress(Protocol):
    def mark_posted(self, part: Part) -> None:
        """Record that everything in the part is in the ledger. Again changes nothing."""
        ...

    def posted_parts(self, window_id: str) -> set[Part]:
        """The parts of the window recorded so far, whatever number of parts each is one of."""
        ...


class JournalWriter(Protocol):
    def post(self, entry: Entry) -> PostResult:
        """Write the entry and move its payment to the next status, both or neither.

        An identical entry that is already there is left alone. Raises PostingConflict if the
        entry ID holds other content, or if the payment is not in the status the entry requires.
        """
        ...


class ExceptionWriter(Protocol):
    def put_exception(self, e: ReconException) -> None:
        """Store an exception. Storing it again changes nothing."""
        ...


class LedgerReader(Protocol):
    def entries(self) -> list[Entry]:
        """Every entry, in no particular order."""
        ...

    def payment_statuses(self) -> dict[str, str]:
        """Status by payment reference."""
        ...

    def exceptions(self) -> list[ReconException]:
        """Every exception, in no particular order."""
        ...


class FactStore(FactRecorder, WindowState, FactReader, PartProgress, Protocol):
    """Every role of the fact store, for a handler that takes them as one."""


class Ledger(JournalWriter, ExceptionWriter, LedgerReader, Protocol):
    """Every role of the ledger, for a handler that takes them as one."""


@dataclass(frozen=True, slots=True)
class OutgoingMessage:
    body: str
    # How long the queue holds the message back before it can be received. A queue that cannot hold
    # a message that long holds it as long as it can.
    delay_seconds: int = 0
    attributes: Mapping[str, str] = field(default_factory=dict)


class MessageSender(Protocol):
    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        """Send the messages, in no particular order. Nothing to send is not an error.

        Raises if any of them could not be sent. Others may have been sent.
        """
        ...


class FileStore(Protocol):
    def lines(self, name: str) -> Iterator[bytes]:
        """The lines of the file without the newline, read as they are asked for.

        Only a newline ends a line, and the last line needs none.
        """
        ...


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    body: str
    # How many times it has been received, counting this one.
    receives: int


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
