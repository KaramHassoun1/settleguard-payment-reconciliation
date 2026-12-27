"""In-memory ports with the same rules as the real adapters, and helpers for any port."""

from threading import Lock

from settleguard.application.ports import Ledger, PostResult
from settleguard.domain.digest import ledger_digest
from settleguard.domain.errors import PostingConflict
from settleguard.domain.journal import STATUS_CHANGES, Entry
from settleguard.domain.matching import ReconException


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


def digest_of(ledger: Ledger) -> str:
    return ledger_digest(ledger.entries(), ledger.payment_statuses(), ledger.exceptions())
