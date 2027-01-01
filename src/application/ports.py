"""What the use cases need from the outside world."""

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum, auto
from typing import Protocol

from application.parts import Part
from domain.events import Evidence, Notice, PaymentCaptured, SettlementRow, WindowClosed
from domain.journal import Entry
from domain.matching import ReconException
from domain.payments import Card, CaseRef, Change, Closing

Fact = PaymentCaptured | SettlementRow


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

        Raises FactConflict if it was closed with other expected counts or another date.
        """
        ...


class FactReader(Protocol):
    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """Every capture and every row of the window, in no particular order."""
        ...

    def load_part(self, part: Part) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        """The captures and rows whose payment reference the part holds, in no particular order."""
        ...


class FactFinder(Protocol):
    def facts_of(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        """The facts that the evidence names, from any window. What is not stored is left out."""
        ...


class PartProgress(Protocol):
    def mark_posted(self, part: Part) -> None:
        """Record that everything in the part is in the ledger. Again changes nothing."""
        ...

    def posted_parts(self, window_id: str) -> set[Part]:
        """The parts of the window recorded so far, whatever number of parts each is one of."""
        ...


class PaymentCards(Protocol):
    def card(self, payment_ref: str) -> Card:
        """The latest card, or one with revision 0 if none is stored."""
        ...

    def apply(self, change: Change) -> bool:
        """Write the change, all of it or nothing. Keeps the waiting list in step with the card.

        False if the stored card is no longer `change.before`, or if the entry exists. Also if the
        exception it opens is there already, or one that it closes is closed. If this card has not
        moved, that can only be a `garbled_reference`. It belongs to no card, so a change of another
        sale's card may have closed it.

        This call writes nothing then, except after a lost response: the change is sent again, and
        what refuses it can be its own first write, which looks like that of another. So the caller
        reads the card again after False, and goes by what it says.
        """
        ...


class CardFinder(Protocol):
    def cards_of(self, payment_refs: Collection[str]) -> dict[str, Card]:
        """The latest card of each payment, or one with revision 0 if none is stored."""
        ...


class RowKeeper(Protocol):
    """Holds the rows that came before their capture, which may come in another window."""

    def keep_rows(self, rows: Sequence[SettlementRow]) -> None:
        """Store rows whose capture is unknown. Again changes nothing."""
        ...

    def kept_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        """The rows stored for the payment from that window, in no particular order."""
        ...


class WaitingList(Protocol):
    def waiting_since(self, section: int, until: date) -> Iterator[str]:
        """References of the section that wait since `until` or longer, the oldest date first.

        Payments may leave the list while it is read.
        """
        ...


class Calendar(Protocol):
    """The latest day that a day message has brought, in place of a clock."""

    def advance(self, day: date) -> None:
        """Store the day, unless the same or a later one is stored."""
        ...

    def latest(self) -> date | None:
        """The latest day, or None if none has started. Sees every `advance` that has returned."""
        ...


class NoticeRecorder(Protocol):
    def add(self, notice: Notice) -> bool:
        """Store the notice. True if it is new, False if it is already there.

        Raises FactConflict if its ID holds other content. A stored notice never changes.
        """
        ...


class NoticeReader(Protocol):
    def notice(self, notice_id: str) -> Notice | None:
        """The notice with this ID, or None if there is none."""
        ...

    def newest(self, first: date | None, last: date | None, limit: int) -> list[Notice]:
        """Up to `limit` notices from `first` to `last`, both included. None leaves that end open.

        The limit is at least 1. The newest day comes first, and within a day the lowest ID.
        """
        ...


class ExceptionWriter(Protocol):
    def open(self, e: ReconException) -> None:
        """Store the exception, unless it is already there, open or closed."""
        ...

    def close(self, closing: Closing) -> None:
        """Store the exception as closed, whether or not it is there. Final."""
        ...


@dataclass(frozen=True, slots=True)
class StoredException:
    """What is stored of an exception now.

    `exception` has the first 1,000 pieces of evidence at most. An ID is made from all of them, so
    `exception.exception_id` can be another ID than the one it is stored under. Go by the ID that
    it was found by.
    """

    exception: ReconException
    # None if it is in no case, and for every closed one, even if it was in a case before.
    case: int | None
    closed_by: Evidence | CaseRef | None  # None while it is open


class OpenExceptions(Protocol):
    def unassigned(self) -> Iterator[str]:
        """The IDs of the exceptions that are open and in no case, in no particular order.

        They are read as they are asked for, and may be closed or put into a case meanwhile. May
        lag behind: one that has just been opened can be missing, and one that has just been closed
        or put into a case can still be there.
        """
        ...


class ExceptionFinder(Protocol):
    def exceptions_of(self, ids: Collection[str]) -> dict[str, StoredException]:
        """The exceptions with these IDs, as they are now. What is not stored is left out.

        An ID may be named more than once.
        """
        ...


class CaseMarks(Protocol):
    """Puts an open exception into one case at most, by the number of the case."""

    def assign(self, exception_id: str, case: int) -> bool:
        """True if the exception is in this case now, so again gives True.

        False, and nothing is written, if it is in another case, closed or not stored.
        """
        ...

    def release(self, exception_id: str, case: int) -> None:
        """Take the exception out of this case.

        Changes nothing if it is in another case or in none, closed or not stored.
        """
        ...


class LedgerReader(Protocol):
    def entries(self) -> list[Entry]:
        """Every entry, in no particular order."""
        ...

    def payment_statuses(self) -> dict[str, str]:
        """Status by payment reference, for every payment that has one."""
        ...

    def cards(self) -> list[Card]:
        """Every card, in no particular order."""
        ...

    def waiting(self) -> set[tuple[date, str]]:
        """Every line of the waiting list: the date of the window and the payment reference."""
        ...

    def exceptions(self) -> list[ReconException]:
        """Every open exception, in no particular order."""
        ...

    def closed_exceptions(self) -> list[Closing]:
        """Every closed exception with what closed it, in no particular order."""
        ...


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
