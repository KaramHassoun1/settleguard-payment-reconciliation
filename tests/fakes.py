"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import date
from threading import Lock

from domain.models.digest import ledger_digest
from domain.models.errors import FactConflict
from domain.models.events import (
    Event,
    Evidence,
    Notice,
    PaymentCaptured,
    SettlementRow,
    WindowClosed,
)
from domain.models.facts import AddResult, Fact
from domain.models.journal import Entry
from domain.models.matching import ReconException
from domain.models.messages import Message, OutgoingMessage
from domain.models.parts import Part
from domain.models.payments import Card, Change, Closing
from domain.models.stored_exceptions import StoredException
from domain.models.waiting import section_of
from domain.ports.calendar import Calendar
from domain.ports.exceptions import CaseMarks, ExceptionFinder, ExceptionWriter, OpenExceptions
from domain.ports.facts import FactFinder, FactReader, FactRecorder, PartProgress, WindowState
from domain.ports.ledger import LedgerReader
from domain.ports.notices import NoticeReader, NoticeRecorder
from domain.ports.payments import CardFinder, PaymentCards, RowKeeper, WaitingList
from domain.ports.queues import MessageQueue, MessageSender
from domain.services.record_fact import RecordFact
from external.dynamodb.adapters.items import EVIDENCE_PER_ITEM
from external.sqlite.adapters.queue import SqliteQueue
from synthetic.generator import Dataset

# For the tests where the date of a window makes no difference.
WINDOW_DATE = date(2027, 1, 1)


class InMemoryExceptions(OpenExceptions, ExceptionFinder, CaseMarks):
    """The exceptions of one ledger in memory, which opens and closes them here."""

    def __init__(self) -> None:
        self._lock = Lock()
        # All by their ID, which takes a hash to compute.
        self._open: dict[str, ReconException] = {}
        self._cases: dict[str, int] = {}  # of open ones
        self._closed: dict[str, Closing] = {}

    def open(self, e: ReconException) -> None:
        id = e.exception_id
        with self._lock:
            if id not in self._closed:
                self._open.setdefault(id, e)

    def close(self, closing: Closing) -> None:
        id = closing.exception.exception_id
        with self._lock:
            self._closed.setdefault(id, closing)
            self._open.pop(id, None)
            self._cases.pop(id, None)

    def has(self, e: ReconException) -> bool:
        id = e.exception_id
        with self._lock:
            return id in self._open or id in self._closed

    def has_closed(self, e: ReconException) -> bool:
        id = e.exception_id
        with self._lock:
            return id in self._closed

    def all_open(self) -> list[ReconException]:
        with self._lock:
            return list(self._open.values())

    def all_closed(self) -> list[Closing]:
        with self._lock:
            return list(self._closed.values())

    def unassigned(self) -> Iterator[str]:
        with self._lock:
            return iter([id for id in self._open if id not in self._cases])

    def exceptions_of(self, ids: Collection[str]) -> dict[str, StoredException]:
        with self._lock:
            found = {id: self._stored(id) for id in ids}
        return {id: stored for id, stored in found.items() if stored is not None}

    def _stored(self, id: str) -> StoredException | None:
        if id in self._closed:
            closing = self._closed[id]
            return StoredException(_shortened(closing.exception), None, closing.closed_by)
        if id in self._open:
            return StoredException(_shortened(self._open[id]), self._cases.get(id), None)
        return None

    def assign(self, exception_id: str, case: int) -> bool:
        with self._lock:
            if exception_id not in self._open:
                return False
            return self._cases.setdefault(exception_id, case) == case

    def release(self, exception_id: str, case: int) -> None:
        with self._lock:
            if self._cases.get(exception_id) == case:
                del self._cases[exception_id]


def _shortened(e: ReconException) -> ReconException:
    return replace(e, evidence=e.evidence[:EVIDENCE_PER_ITEM])


class InMemoryLedger(
    PaymentCards, CardFinder, RowKeeper, WaitingList, ExceptionWriter, LedgerReader
):
    """`exception_store` is where others find and mark the exceptions of this ledger."""

    def __init__(self) -> None:
        self.exception_store = InMemoryExceptions()
        self._lock = Lock()
        self._entries: dict[str, Entry] = {}
        self._cards: dict[str, Card] = {}
        self._waiting: set[tuple[date, str]] = set()
        self._rows: defaultdict[tuple[str, str], dict[str, SettlementRow]] = defaultdict(dict)

    def card(self, payment_ref: str) -> Card:
        with self._lock:
            return self._cards.get(payment_ref, Card(payment_ref))

    def cards_of(self, payment_refs: Collection[str]) -> dict[str, Card]:
        with self._lock:
            return {ref: self._cards.get(ref, Card(ref)) for ref in payment_refs}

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
                self.exception_store.open(change.opens)
            for closing in change.closes:
                self.exception_store.close(closing)
            return True

    def _refuses(self, change: Change) -> bool:
        before, entry, opens = change.before, change.entry, change.opens
        stored = self._cards.get(before.payment_ref, Card(before.payment_ref))
        return (
            stored.revision != before.revision
            or (entry is not None and entry.entry_id in self._entries)
            or (opens is not None and self.exception_store.has(opens))
            or any(self.exception_store.has_closed(c.exception) for c in change.closes)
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

    def open(self, e: ReconException) -> None:
        with self._lock:
            self.exception_store.open(e)

    def close(self, closing: Closing) -> None:
        with self._lock:
            self.exception_store.close(closing)

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._entries.values())

    def payment_statuses(self) -> dict[str, str]:
        with self._lock:
            return {ref: card.status for ref, card in self._cards.items() if card.status}

    def cards(self) -> list[Card]:
        with self._lock:
            return list(self._cards.values())

    def keeps_rows(self) -> bool:
        with self._lock:
            return any(self._rows.values())

    def waiting(self) -> set[tuple[date, str]]:
        with self._lock:
            return set(self._waiting)

    def exceptions(self) -> list[ReconException]:
        return self.exception_store.all_open()

    def closed_exceptions(self) -> list[Closing]:
        return self.exception_store.all_closed()


class InMemoryFactStore(FactRecorder, WindowState, FactReader, FactFinder, PartProgress):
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

    def facts_of(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        with self._lock:
            found = {e: self._facts[e.window_id].get(e.event_id) for e in evidence}
        return {e: fact for e, fact in found.items() if fact is not None}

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


class InMemoryCalendar(Calendar):
    def __init__(self) -> None:
        self._lock = Lock()
        self._latest: date | None = None

    def advance(self, day: date) -> None:
        with self._lock:
            if self._latest is None or day > self._latest:
                self._latest = day

    def latest(self) -> date | None:
        with self._lock:
            return self._latest


class InMemoryNotices(NoticeRecorder, NoticeReader):
    def __init__(self) -> None:
        self._lock = Lock()
        self._notices: dict[str, Notice] = {}

    def add(self, notice: Notice) -> bool:
        with self._lock:
            stored = self._notices.get(notice.notice_id)
            if stored is None:
                self._notices[notice.notice_id] = notice
                return True
        if stored != notice:
            raise FactConflict(f"notice {notice.notice_id} is already recorded with other content")
        return False

    def notice(self, notice_id: str) -> Notice | None:
        with self._lock:
            return self._notices.get(notice_id)

    def newest(self, first: date | None, last: date | None, limit: int) -> list[Notice]:
        with self._lock:
            by_id = sorted(self._notices.values(), key=lambda notice: notice.notice_id)
        found = [
            notice
            for notice in by_id
            if (first is None or first <= notice.notice_date)
            and (last is None or notice.notice_date <= last)
        ]
        return sorted(found, key=lambda notice: notice.notice_date, reverse=True)[:limit]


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
    """Stops just before the given write, counting changes of a card and exceptions."""

    def __init__(self, stop_at: int) -> None:
        super().__init__()
        self.stop_at = stop_at
        self.writes = 0

    def _count(self) -> None:
        self.writes += 1
        if self.writes == self.stop_at:
            raise Interrupted

    def apply(self, change: Change) -> bool:
        self._count()
        return super().apply(change)

    def open(self, e: ReconException) -> None:
        self._count()
        super().open(e)

    def close(self, closing: Closing) -> None:
        self._count()
        super().close(closing)


class RefusingLedger(InMemoryLedger):
    """Refuses every change of one payment, although its card is as it was read.

    A table does so if it holds an entry of a payment without its card.
    """

    def __init__(self, payment_ref: str) -> None:
        super().__init__()
        self._payment_ref = payment_ref
        self.refuses = True

    def apply(self, change: Change) -> bool:
        if self.refuses and change.before.payment_ref == self._payment_ref:
            return False
        return super().apply(change)


class ForgetfulLedger(InMemoryLedger):
    """Writes one change and says that it did not, as after a lost response."""

    forgets = False

    def apply(self, change: Change) -> bool:
        written = super().apply(change)
        if self.forgets:
            assert written
            self.forgets = False
            return False
        return written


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


def contents(ledger: LedgerReader) -> tuple[object, ...]:
    """Everything that can be read back. Kept rows are not in it, because a ledger has no way to
    list them.
    """
    return (
        sorted(ledger.entries(), key=lambda e: e.entry_id),
        ledger.payment_statuses(),
        sorted(ledger.cards(), key=lambda c: c.payment_ref),
        ledger.waiting(),
        sorted(ledger.exceptions(), key=lambda e: e.exception_id),
        sorted(ledger.closed_exceptions(), key=lambda c: c.exception.exception_id),
    )


def open_result(ledger: LedgerReader) -> tuple[object, ...]:
    """What has to be the same in any order. Closed exceptions tell what had arrived by then."""
    return (
        sorted(ledger.entries(), key=lambda e: e.entry_id),
        ledger.payment_statuses(),
        ledger.waiting(),
        sorted(ledger.exceptions(), key=lambda e: e.exception_id),
    )


def is_empty(ledger: InMemoryLedger) -> bool:
    return not (any(contents(ledger)) or ledger.keeps_rows())


def facts_of(data: Dataset) -> list[Fact]:
    return [*data.captures, *data.rows]


def window_of(window_id: str, window_date: date, facts: Iterable[Fact]) -> tuple[Event, ...]:
    """The facts, and a close event that counts them."""
    facts = list(facts)
    captures = sum(isinstance(fact, PaymentCaptured) for fact in facts)
    close = WindowClosed("close", window_id, captures, len(facts) - captures, window_date)
    return (*facts, close)


def digest_of(ledger: LedgerReader) -> str:
    return ledger_digest(ledger.entries(), ledger.payment_statuses(), ledger.exceptions())
