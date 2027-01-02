"""What the commands share when they check a ledger and print the result."""

from collections import defaultdict
from collections.abc import Iterable

from domain.models.journal_entry import JournalEntry, calculate_trial_balance


def balances_to_zero(entries: Iterable[JournalEntry]) -> bool:
    """Whether the accounts add up to zero in every currency."""
    totals: defaultdict[str, int] = defaultdict(int)
    for (_, currency), balance in calculate_trial_balance(entries).items():
        totals[currency] += balance
    return not any(totals.values())


def verdict(ok: bool) -> str:
    return "ok" if ok else "FAILED"
