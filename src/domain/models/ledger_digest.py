"""One hash for a whole ledger, so that two ledgers can be compared."""

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict

from domain.models.journal_entry import JournalEntry
from domain.models.payment_match import ReconciliationException


def calculate_ledger_digest(
    entries: Iterable[JournalEntry],
    statuses: Mapping[str, str],
    exceptions: Iterable[ReconciliationException],
) -> str:
    """The order of the arguments' items does not matter, but repeated items do."""
    ledger = {
        "entries": sorted(_canonical(asdict(entry)) for entry in entries),
        "statuses": dict(statuses),
        "exceptions": sorted(_canonical(asdict(exception)) for exception in exceptions),
    }
    return hashlib.sha256(_canonical(ledger).encode()).hexdigest()


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
