"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import date
from threading import Lock

from domain.models.errors import FactConflictError
from domain.models.events import (
    Event,
    Evidence,
    Notice,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.fact import Fact, FactAddResult
from domain.models.journal_entry import JournalEntry
from domain.models.ledger_digest import calculate_ledger_digest
from domain.models.message import OutgoingMessage, ReceivedMessage
from domain.models.payment_card import ExceptionClosing, PaymentCard, PaymentChange
from domain.models.payment_match import ReconciliationException
from domain.models.stored_exception import StoredException
from domain.models.waiting_section import calculate_section
from domain.models.window_part import WindowPart
from domain.ports.calendar_port import CalendarPort
from domain.ports.case_assignment_port import CaseAssignmentPort
from domain.ports.early_row_port import EarlyRowPort
from domain.ports.exception_finder_port import ExceptionFinderPort
from domain.ports.exception_writer_port import ExceptionWriterPort
from domain.ports.fact_finder_port import FactFinderPort
from domain.ports.fact_reader_port import FactReaderPort
from domain.ports.fact_recorder_port import FactRecorderPort
from domain.ports.ledger_reader_port import LedgerReaderPort
from domain.ports.message_queue_port import MessageQueuePort
from domain.ports.message_sender_port import MessageSenderPort
from domain.ports.notice_reader_port import NoticeReaderPort
from domain.ports.notice_recorder_port import NoticeRecorderPort
from domain.ports.open_exception_port import OpenExceptionPort
from domain.ports.payment_card_finder_port import PaymentCardFinderPort
from domain.ports.payment_card_port import PaymentCardPort
from domain.ports.waiting_list_port import WaitingListPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from domain.ports.window_state_port import WindowStatePort
from domain.services.fact_recording_service import FactRecordingService
from external.dynamodb.adapters.items import EVIDENCE_PER_ITEM
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from synthetic.generator import Dataset

# For the tests where the date of a window makes no difference.
WINDOW_DATE = date(2027, 1, 1)


class ExceptionInMemoryAdapter(OpenExceptionPort, ExceptionFinderPort, CaseAssignmentPort):
    """The exceptions of one ledger in memory, which opens and closes them here."""

    def __init__(self) -> None:
        self._lock = Lock()
        # All by their ID, which takes a hash to compute.
        self._open: dict[str, ReconciliationException] = {}
        self._cases: dict[str, int] = {}  # of open ones
        self._closed: dict[str, ExceptionClosing] = {}

    def open(self, e: ReconciliationException) -> None:
        id = e.exception_id
        with self._lock:
            if id not in self._closed:
                self._open.setdefault(id, e)

    def close(self, closing: ExceptionClosing) -> None:
        id = closing.exception.exception_id
        with self._lock:
            self._closed.setdefault(id, closing)
            self._open.pop(id, None)
            self._cases.pop(id, None)

    def has(self, e: ReconciliationException) -> bool:
        id = e.exception_id
        with self._lock:
            return id in self._open or id in self._closed

    def has_closed(self, e: ReconciliationException) -> bool:
        id = e.exception_id
        with self._lock:
            return id in self._closed

    def all_open(self) -> list[ReconciliationException]:
        with self._lock:
            return list(self._open.values())

    def all_closed(self) -> list[ExceptionClosing]:
        with self._lock:
            return list(self._closed.values())

    def list_unassigned_exception_ids(self) -> Iterator[str]:
        with self._lock:
            return iter([id for id in self._open if id not in self._cases])

    def list_exceptions_by_id(self, ids: Collection[str]) -> dict[str, StoredException]:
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

    def assign_exception_to_case(self, exception_id: str, case: int) -> bool:
        with self._lock:
            if exception_id not in self._open:
                return False
            return self._cases.setdefault(exception_id, case) == case

    def release_exception_from_case(self, exception_id: str, case: int) -> None:
        with self._lock:
            if self._cases.get(exception_id) == case:
                del self._cases[exception_id]


def _shortened(e: ReconciliationException) -> ReconciliationException:
    return replace(e, evidence=e.evidence[:EVIDENCE_PER_ITEM])


class LedgerInMemoryAdapter(
    PaymentCardPort,
    PaymentCardFinderPort,
    EarlyRowPort,
    WaitingListPort,
    ExceptionWriterPort,
    LedgerReaderPort,
):
    """`exception_store` is where others find and mark the exceptions of this ledger."""

    def __init__(self) -> None:
        self.exception_store = ExceptionInMemoryAdapter()
        self._lock = Lock()
        self._entries: dict[str, JournalEntry] = {}
        self._cards: dict[str, PaymentCard] = {}
        self._waiting: set[tuple[date, str]] = set()
        self._rows: defaultdict[tuple[str, str], dict[str, SettlementRow]] = defaultdict(dict)

    def get_payment_card(self, payment_ref: str) -> PaymentCard:
        with self._lock:
            return self._cards.get(payment_ref, PaymentCard(payment_ref))

    def list_payment_cards_by_ref(self, payment_refs: Collection[str]) -> dict[str, PaymentCard]:
        with self._lock:
            return {ref: self._cards.get(ref, PaymentCard(ref)) for ref in payment_refs}

    def apply_payment_change(self, change: PaymentChange) -> bool:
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

    def _refuses(self, change: PaymentChange) -> bool:
        before, entry, opens = change.before, change.entry, change.opens
        stored = self._cards.get(before.payment_ref, PaymentCard(before.payment_ref))
        return (
            stored.revision != before.revision
            or (entry is not None and entry.entry_id in self._entries)
            or (opens is not None and self.exception_store.has(opens))
            or any(self.exception_store.has_closed(c.exception) for c in change.closes)
        )

    def add_early_rows(self, rows: Sequence[SettlementRow]) -> None:
        with self._lock:
            for row in rows:
                self._rows[row.payment_ref, row.window_id][row.event_id] = row

    def list_early_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        with self._lock:
            return list(self._rows[payment_ref, window_id].values())

    def list_waiting_payment_refs(self, section: int, until: date) -> Iterator[str]:
        with self._lock:
            lines = sorted(self._waiting)
        return (ref for day, ref in lines if day <= until and calculate_section(ref) == section)

    def open_exception(self, e: ReconciliationException) -> None:
        with self._lock:
            self.exception_store.open(e)

    def close_exception(self, closing: ExceptionClosing) -> None:
        with self._lock:
            self.exception_store.close(closing)

    def list_entries(self) -> list[JournalEntry]:
        with self._lock:
            return list(self._entries.values())

    def list_payment_statuses(self) -> dict[str, str]:
        with self._lock:
            return {ref: card.status for ref, card in self._cards.items() if card.status}

    def list_payment_cards(self) -> list[PaymentCard]:
        with self._lock:
            return list(self._cards.values())

    def keeps_rows(self) -> bool:
        with self._lock:
            return any(self._rows.values())

    def list_waiting_payments(self) -> set[tuple[date, str]]:
        with self._lock:
            return set(self._waiting)

    def list_open_exceptions(self) -> list[ReconciliationException]:
        return self.exception_store.all_open()

    def list_closed_exceptions(self) -> list[ExceptionClosing]:
        return self.exception_store.all_closed()


class FactInMemoryAdapter(
    FactRecorderPort, WindowStatePort, FactReaderPort, FactFinderPort, WindowPartProgressPort
):
    def __init__(self) -> None:
        self._lock = Lock()
        self._facts: defaultdict[str, dict[str, Fact]] = defaultdict(dict)
        self._closed: dict[str, WindowClosedEvent] = {}
        self._posted: set[WindowPart] = set()

    def add_fact(self, fact: Fact) -> FactAddResult:
        with self._lock:
            stored = self._facts[fact.window_id].get(fact.event_id)
            if stored == fact:
                return FactAddResult.EXISTS
            if stored is not None:
                raise FactConflictError(f"{fact.event_id} is already recorded with other content")
            if fact.window_id in self._closed:
                return FactAddResult.WINDOW_CLOSED
            self._facts[fact.window_id][fact.event_id] = fact
            return FactAddResult.ADDED

    def get_fact_counts(self, window_id: str) -> tuple[int, int]:
        captures, rows = self.list_facts_for_window(window_id)
        return len(captures), len(rows)

    def list_facts_for_window(
        self, window_id: str
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        with self._lock:
            facts = list(self._facts[window_id].values())
        captures = [fact for fact in facts if isinstance(fact, PaymentCapturedEvent)]
        rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
        return captures, rows

    def list_facts_for_part(
        self, part: WindowPart
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        captures, rows = self.list_facts_for_window(part.window_id)
        return (
            [capture for capture in captures if part.holds(capture.payment_ref)],
            [row for row in rows if part.holds(row.payment_ref)],
        )

    def list_facts_by_evidence(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        with self._lock:
            found = {e: self._facts[e.window_id].get(e.event_id) for e in evidence}
        return {e: fact for e, fact in found.items() if fact is not None}

    def find_window_closed_event(self, window_id: str) -> WindowClosedEvent | None:
        with self._lock:
            return self._closed.get(window_id)

    def mark_window_closed(self, event: WindowClosedEvent) -> None:
        with self._lock:
            closed = self._closed.setdefault(event.window_id, event)
        if not closed.agrees_with(event):
            raise FactConflictError(
                f"window {event.window_id} is already closed with other counts or another date"
            )

    def mark_part_posted(self, part: WindowPart) -> None:
        with self._lock:
            self._posted.add(part)

    def list_posted_parts(self, window_id: str) -> set[WindowPart]:
        with self._lock:
            return {part for part in self._posted if part.window_id == window_id}


class CalendarInMemoryAdapter(CalendarPort):
    def __init__(self) -> None:
        self._lock = Lock()
        self._latest: date | None = None

    def advance_to_day(self, day: date) -> None:
        with self._lock:
            if self._latest is None or day > self._latest:
                self._latest = day

    def find_latest_day(self) -> date | None:
        with self._lock:
            return self._latest


class NoticeInMemoryAdapter(NoticeRecorderPort, NoticeReaderPort):
    def __init__(self) -> None:
        self._lock = Lock()
        self._notices: dict[str, Notice] = {}

    def add_notice(self, notice: Notice) -> bool:
        with self._lock:
            stored = self._notices.get(notice.notice_id)
            if stored is None:
                self._notices[notice.notice_id] = notice
                return True
        if stored != notice:
            raise FactConflictError(
                f"notice {notice.notice_id} is already recorded with other content"
            )
        return False

    def find_notice(self, notice_id: str) -> Notice | None:
        with self._lock:
            return self._notices.get(notice_id)

    def list_newest_notices(
        self, first: date | None, last: date | None, limit: int
    ) -> list[Notice]:
        with self._lock:
            by_id = sorted(self._notices.values(), key=lambda notice: notice.notice_id)
        found = [
            notice
            for notice in by_id
            if (first is None or first <= notice.notice_date)
            and (last is None or notice.notice_date <= last)
        ]
        return sorted(found, key=lambda notice: notice.notice_date, reverse=True)[:limit]


class MessageQueueInMemoryAdapter(MessageQueuePort):
    def __init__(self) -> None:
        self._messages: dict[str, ReceivedMessage] = {}
        self._ready: deque[str] = deque()
        self._dead: list[tuple[str, str]] = []
        self._sent = 0

    def send(self, bodies: Iterable[str]) -> None:
        for body in list(bodies):
            self._sent += 1
            self._messages[str(self._sent)] = ReceivedMessage(str(self._sent), body, 0)
            self._ready.append(str(self._sent))

    def receive_message(self) -> ReceivedMessage | None:
        if not self._ready:
            return None
        message = self._messages[self._ready.popleft()]
        message = replace(message, receives=message.receives + 1)
        self._messages[message.id] = message
        return message

    def acknowledge_message(self, id: str) -> None:
        self._messages.pop(id, None)

    def requeue_message(self, id: str) -> None:
        if id in self._messages:
            self._ready.append(id)

    def set_message_aside(self, id: str, error: str) -> None:
        message = self._messages.pop(id, None)
        if message is not None:
            self._dead.append((message.body, error))

    def pending(self) -> int:
        return len(self._messages)

    def dead_letters(self) -> list[tuple[str, str]]:
        return list(self._dead)


# The two queues, for tests that also send and count, which `MessageQueuePort` has no method for.
Queue = MessageQueueInMemoryAdapter | MessageSqliteAdapter


class MessageInMemoryAdapter(MessageSenderPort):
    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        self.messages.extend(messages)


class Interrupted(Exception):
    """Stands for a process that stops part way."""


class InterruptedLedger(LedgerInMemoryAdapter):
    """Stops just before the given write, counting changes of a card and exceptions."""

    def __init__(self, stop_at: int) -> None:
        super().__init__()
        self.stop_at = stop_at
        self.writes = 0

    def _count(self) -> None:
        self.writes += 1
        if self.writes == self.stop_at:
            raise Interrupted

    def apply_payment_change(self, change: PaymentChange) -> bool:
        self._count()
        return super().apply_payment_change(change)

    def open_exception(self, e: ReconciliationException) -> None:
        self._count()
        super().open_exception(e)

    def close_exception(self, closing: ExceptionClosing) -> None:
        self._count()
        super().close_exception(closing)


class RefusingLedger(LedgerInMemoryAdapter):
    """Refuses every change of one payment, although its card is as it was read.

    A table does so if it holds an entry of a payment without its card.
    """

    def __init__(self, payment_ref: str) -> None:
        super().__init__()
        self._payment_ref = payment_ref
        self.refuses = True

    def apply_payment_change(self, change: PaymentChange) -> bool:
        if self.refuses and change.before.payment_ref == self._payment_ref:
            return False
        return super().apply_payment_change(change)


class ForgetfulLedger(LedgerInMemoryAdapter):
    """Writes one change and says that it did not, as after a lost response."""

    forgets = False

    def apply_payment_change(self, change: PaymentChange) -> bool:
        written = super().apply_payment_change(change)
        if self.forgets:
            assert written
            self.forgets = False
            return False
        return written


class AddsBeforeClosing(FactInMemoryAdapter):
    """Another worker records one more fact between the count and the close."""

    def __init__(self, extra: Fact) -> None:
        super().__init__()
        self._extra = extra

    def mark_window_closed(self, event: WindowClosedEvent) -> None:
        self.add_fact(self._extra)
        super().mark_window_closed(event)


class LosesFacts(FactInMemoryAdapter):
    """Breaks its contract: the captures of a window are missing once it is closed."""

    def list_facts_for_window(
        self, window_id: str
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        captures, rows = super().list_facts_for_window(window_id)
        return ([] if self.find_window_closed_event(window_id) else captures), rows


def stored(facts: Iterable[Fact]) -> FactInMemoryAdapter:
    store = FactInMemoryAdapter()
    for fact in facts:
        assert FactRecordingService(store).record_fact(fact)
    return store


def contents(ledger: LedgerReaderPort) -> tuple[object, ...]:
    """Everything that can be read back. Kept rows are not in it, because a ledger has no way to
    list them.
    """
    return (
        sorted(ledger.list_entries(), key=lambda e: e.entry_id),
        ledger.list_payment_statuses(),
        sorted(ledger.list_payment_cards(), key=lambda c: c.payment_ref),
        ledger.list_waiting_payments(),
        sorted(ledger.list_open_exceptions(), key=lambda e: e.exception_id),
        sorted(ledger.list_closed_exceptions(), key=lambda c: c.exception.exception_id),
    )


def open_result(ledger: LedgerReaderPort) -> tuple[object, ...]:
    """What has to be the same in any order. Closed exceptions tell what had arrived by then."""
    return (
        sorted(ledger.list_entries(), key=lambda e: e.entry_id),
        ledger.list_payment_statuses(),
        ledger.list_waiting_payments(),
        sorted(ledger.list_open_exceptions(), key=lambda e: e.exception_id),
    )


def is_empty(ledger: LedgerInMemoryAdapter) -> bool:
    return not (any(contents(ledger)) or ledger.keeps_rows())


def facts_of(data: Dataset) -> list[Fact]:
    return [*data.captures, *data.rows]


def window_of(window_id: str, window_date: date, facts: Iterable[Fact]) -> tuple[Event, ...]:
    """The facts, and a close event that counts them."""
    facts = list(facts)
    captures = sum(isinstance(fact, PaymentCapturedEvent) for fact in facts)
    close = WindowClosedEvent("close", window_id, captures, len(facts) - captures, window_date)
    return (*facts, close)


def digest_of(ledger: LedgerReaderPort) -> str:
    return calculate_ledger_digest(
        ledger.list_entries(), ledger.list_payment_statuses(), ledger.list_open_exceptions()
    )
