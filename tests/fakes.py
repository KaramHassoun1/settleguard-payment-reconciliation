"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import date
from threading import Lock

from adapters.sqlite.queue import SqliteQueue
from application.parts import Part
from application.ports import (
    AddResult,
    ExceptionWriter,
    Fact,
    FactReader,
    FactRecorder,
    JournalWriter,
    LedgerReader,
    Message,
    MessageQueue,
    MessageSender,
    OutgoingMessage,
    PartProgress,
    PaymentCards,
    PostResult,
    RowKeeper,
    WaitingList,
    WindowState,
)
from application.use_cases.record_fact import RecordFact
from application.waiting import section_of
from domain.digest import ledger_digest
from domain.errors import FactConflict, PostingConflict
from domain.events import PaymentCaptured, SettlementRow, WindowClosed
from domain.journal import STATUS_CHANGES, Entry
from domain.matching import ReconException
from domain.payments import Card, Change, Closing
from synthetic.generator import Dataset

# For the tests where the date of a window makes no difference.
WINDOW_DATE = date(2027, 1, 1)


class InMemoryLedger(
    JournalWriter, PaymentCards, RowKeeper, WaitingList, ExceptionWriter, LedgerReader
):
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[str, Entry] = {}
        # Of the payments that `post` moved. A payment that a change moved has its status on a card.
        self._statuses: dict[str, str] = {}
        self._cards: dict[str, Card] = {}
        self._waiting: set[tuple[date, str]] = set()
        self._rows: defaultdict[tuple[str, str], dict[str, SettlementRow]] = defaultdict(dict)
        self._exceptions: dict[str, ReconException] = {}  # the open ones
        self._closed: dict[str, Closing] = {}

    def post(self, entry: Entry) -> PostResult:
        before, after = STATUS_CHANGES[entry.kind]
        with self._lock:
            posted = self._entries.get(entry.entry_id)
            if posted == entry:
                return PostResult.ALREADY_POSTED
            if posted is not None:
                raise PostingConflict(f"{entry.entry_id} is already posted with other content")
            if self._statuses.get(entry.payment_ref) != before:
                raise PostingConflict(f"{entry.entry_id} needs the payment to be {before}")
            self._entries[entry.entry_id] = entry
            self._statuses[entry.payment_ref] = after
            return PostResult.POSTED

    def card(self, payment_ref: str) -> Card:
        with self._lock:
            return self._cards.get(payment_ref, Card(payment_ref))

    def apply(self, change: Change) -> bool:
        with self._lock:
            if self._refuses(change):
                return False
            before, after = change.before, change.after
            self._cards[after.payment_ref] = after
            if change.entry is not None:
                self._entries[change.entry.entry_id] = change.entry
            if before.waiting_date is not None:
                self._waiting.discard((before.waiting_date, before.payment_ref))
            if after.waiting_date is not None:
                self._waiting.add((after.waiting_date, after.payment_ref))
            if change.opens is not None:
                self._open(change.opens)
            if change.closes is not None:
                self._close(change.closes)
            return True

    def _refuses(self, change: Change) -> bool:
        before, entry, opens, closes = change.before, change.entry, change.opens, change.closes
        stored = self._cards.get(before.payment_ref, Card(before.payment_ref))
        return (
            stored.revision != before.revision
            or (entry is not None and entry.entry_id in self._entries)
            or (opens is not None and self._knows(opens))
            or (closes is not None and closes.exception.exception_id in self._closed)
        )

    def keep_rows(self, rows: Sequence[SettlementRow]) -> None:
        with self._lock:
            for row in rows:
                self._rows[row.payment_ref, row.window_id][row.event_id] = row

    def kept_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        with self._lock:
            return list(self._rows[payment_ref, window_id].values())

    def waiting_since(self, section: int, until: date) -> Iterator[str]:
        with self._lock:
            lines = sorted(self._waiting)
        return (ref for day, ref in lines if day <= until and section_of(ref) == section)

    def put_exception(self, e: ReconException) -> None:
        with self._lock:
            self._exceptions[e.exception_id] = e

    def open(self, e: ReconException) -> None:
        with self._lock:
            self._open(e)

    def close(self, closing: Closing) -> None:
        with self._lock:
            self._close(closing)

    def _knows(self, e: ReconException) -> bool:
        return e.exception_id in self._exceptions or e.exception_id in self._closed

    def _open(self, e: ReconException) -> None:
        if not self._knows(e):
            self._exceptions[e.exception_id] = e

    def _close(self, closing: Closing) -> None:
        self._closed.setdefault(closing.exception.exception_id, closing)
        self._exceptions.pop(closing.exception.exception_id, None)

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._entries.values())

    def payment_statuses(self) -> dict[str, str]:
        with self._lock:
            on_cards = {ref: card.status for ref, card in self._cards.items() if card.status}
            return self._statuses | on_cards

    def cards(self) -> list[Card]:
        with self._lock:
            return list(self._cards.values())

    def waiting(self) -> set[tuple[date, str]]:
        with self._lock:
            return set(self._waiting)

    def exceptions(self) -> list[ReconException]:
        with self._lock:
            return list(self._exceptions.values())

    def closed_exceptions(self) -> list[Closing]:
        with self._lock:
            return list(self._closed.values())


class InMemoryFactStore(FactRecorder, WindowState, FactReader, PartProgress):
    def __init__(self) -> None:
        self._lock = Lock()
        self._facts: defaultdict[str, dict[str, Fact]] = defaultdict(dict)
        self._closed: dict[str, WindowClosed] = {}
        self._posted: set[Part] = set()

    def add(self, fact: Fact) -> AddResult:
        with self._lock:
            stored = self._facts[fact.window_id].get(fact.event_id)
            if stored == fact:
                return AddResult.EXISTS
            if stored is not None:
                raise FactConflict(f"{fact.event_id} is already recorded with other content")
            if fact.window_id in self._closed:
                return AddResult.WINDOW_CLOSED
            self._facts[fact.window_id][fact.event_id] = fact
            return AddResult.ADDED

    def counts(self, window_id: str) -> tuple[int, int]:
        captures, rows = self.load(window_id)
        return len(captures), len(rows)

    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        with self._lock:
            facts = list(self._facts[window_id].values())
        captures = [fact for fact in facts if isinstance(fact, PaymentCaptured)]
        rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
        return captures, rows

    def load_part(self, part: Part) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        captures, rows = self.load(part.window_id)
        return (
            [capture for capture in captures if part.holds(capture.payment_ref)],
            [row for row in rows if part.holds(row.payment_ref)],
        )

    def closed_window(self, window_id: str) -> WindowClosed | None:
        with self._lock:
            return self._closed.get(window_id)

    def mark_closed(self, event: WindowClosed) -> None:
        with self._lock:
            closed = self._closed.setdefault(event.window_id, event)
        if not closed.agrees_with(event):
            raise FactConflict(
                f"window {event.window_id} is already closed with other counts or another date"
            )

    def mark_posted(self, part: Part) -> None:
        with self._lock:
            self._posted.add(part)

    def posted_parts(self, window_id: str) -> set[Part]:
        with self._lock:
            return {part for part in self._posted if part.window_id == window_id}


class InMemoryQueue(MessageQueue):
    def __init__(self) -> None:
        self._messages: dict[str, Message] = {}
        self._ready: deque[str] = deque()
        self._dead: list[tuple[str, str]] = []
        self._sent = 0

    def send(self, bodies: Iterable[str]) -> None:
        for body in list(bodies):
            self._sent += 1
            self._messages[str(self._sent)] = Message(str(self._sent), body, 0)
            self._ready.append(str(self._sent))

    def receive(self) -> Message | None:
        if not self._ready:
            return None
        message = self._messages[self._ready.popleft()]
        message = replace(message, receives=message.receives + 1)
        self._messages[message.id] = message
        return message

    def ack(self, id: str) -> None:
        self._messages.pop(id, None)

    def requeue(self, id: str) -> None:
        if id in self._messages:
            self._ready.append(id)

    def dead_letter(self, id: str, error: str) -> None:
        message = self._messages.pop(id, None)
        if message is not None:
            self._dead.append((message.body, error))

    def pending(self) -> int:
        return len(self._messages)

    def dead_letters(self) -> list[tuple[str, str]]:
        return list(self._dead)


# The two queues, for tests that also send and count, which the MessageQueue port has no method for.
Queue = InMemoryQueue | SqliteQueue


class RecordingSender(MessageSender):
    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        self.messages.extend(messages)


class Interrupted(Exception):
    """Stands for a process that stops part way."""


class InterruptedLedger(InMemoryLedger):
    """Stops at the given write, counting entries and exceptions."""

    def __init__(self, stop_at: int) -> None:
        super().__init__()
        self.stop_at = stop_at
        self.writes = 0

    def _count(self) -> None:
        self.writes += 1
        if self.writes == self.stop_at:
            raise Interrupted

    def post(self, entry: Entry) -> PostResult:
        self._count()
        return super().post(entry)

    def put_exception(self, e: ReconException) -> None:
        self._count()
        super().put_exception(e)


class AddsBeforeClosing(InMemoryFactStore):
    """Another worker records one more fact between the count and the close."""

    def __init__(self, extra: Fact) -> None:
        super().__init__()
        self._extra = extra

    def mark_closed(self, event: WindowClosed) -> None:
        self.add(self._extra)
        super().mark_closed(event)


class LosesFacts(InMemoryFactStore):
    """Breaks its contract: the captures of a window are missing once it is closed."""

    def load(self, window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
        captures, rows = super().load(window_id)
        return ([] if self.closed_window(window_id) else captures), rows


def stored(facts: Iterable[Fact]) -> InMemoryFactStore:
    store = InMemoryFactStore()
    for fact in facts:
        assert RecordFact(store)(fact)
    return store


def is_empty(ledger: LedgerReader) -> bool:
    return not (ledger.entries() or ledger.payment_statuses() or ledger.exceptions())


def facts_of(data: Dataset) -> list[Fact]:
    return [*data.captures, *data.rows]


def digest_of(ledger: LedgerReader) -> str:
    return ledger_digest(ledger.entries(), ledger.payment_statuses(), ledger.exceptions())
