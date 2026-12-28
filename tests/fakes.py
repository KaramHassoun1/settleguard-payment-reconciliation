"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import replace
from threading import Lock

from settleguard.application.ports import AddResult, Fact, Ledger, Message, PostResult
from settleguard.domain.digest import ledger_digest
from settleguard.domain.errors import FactConflict, PostingConflict
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.journal import STATUS_CHANGES, Entry
from settleguard.domain.matching import ReconException
from settleguard.synthetic.generator import Dataset


class InMemoryLedger:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[str, Entry] = {}
        self._statuses: dict[str, str] = {}
        self._exceptions: dict[str, ReconException] = {}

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

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._entries.values())

    def payment_statuses(self) -> dict[str, str]:
        with self._lock:
            return dict(self._statuses)

    def put_exception(self, e: ReconException) -> None:
        with self._lock:
            self._exceptions[e.exception_id] = e

    def exceptions(self) -> list[ReconException]:
        with self._lock:
            return list(self._exceptions.values())


class InMemoryFactStore:
    def __init__(self) -> None:
        self._lock = Lock()
        self._facts: defaultdict[str, dict[str, Fact]] = defaultdict(dict)
        self._closed: dict[str, WindowClosed] = {}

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

    def closed_window(self, window_id: str) -> WindowClosed | None:
        with self._lock:
            return self._closed.get(window_id)

    def mark_closed(self, event: WindowClosed) -> None:
        with self._lock:
            closed = self._closed.setdefault(event.window_id, event)
        if closed.expected_counts != event.expected_counts:
            raise FactConflict(f"window {event.window_id} is already closed with other counts")


class InMemoryQueue:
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


def facts_of(data: Dataset) -> list[Fact]:
    return [*data.captures, *data.rows]


def digest_of(ledger: Ledger) -> str:
    return ledger_digest(ledger.entries(), ledger.payment_statuses(), ledger.exceptions())
