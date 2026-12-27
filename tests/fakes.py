"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from collections import defaultdict
from threading import Lock

from settleguard.application.ports import Fact, Ledger, PostResult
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

    def add(self, fact: Fact) -> bool:
        with self._lock:
            if self._holds(fact):
                return False
            self._facts[fact.window_id][fact.event_id] = fact
            return True

    def contains(self, fact: Fact) -> bool:
        with self._lock:
            return self._holds(fact)

    def remove(self, fact: Fact) -> None:
        with self._lock:
            self._facts[fact.window_id].pop(fact.event_id, None)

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
        if (closed.expected_captures, closed.expected_rows) != (
            event.expected_captures,
            event.expected_rows,
        ):
            raise FactConflict(f"window {event.window_id} is already closed with other counts")

    def _holds(self, fact: Fact) -> bool:
        stored = self._facts[fact.window_id].get(fact.event_id)
        if stored is not None and stored != fact:
            raise FactConflict(f"{fact.event_id} is already recorded with other content")
        return stored is not None


def facts_of(data: Dataset) -> list[Fact]:
    return [*data.captures, *data.rows]


def digest_of(ledger: Ledger) -> str:
    return ledger_digest(ledger.entries(), ledger.payment_statuses(), ledger.exceptions())
