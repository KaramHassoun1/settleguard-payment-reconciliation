"""Double-entry journal entries. An unbalanced entry cannot be constructed."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from settleguard.domain.events import PaymentCaptured
from settleguard.domain.matching import Match

type Side = Literal["D", "C"]
type EntryKind = Literal["capture", "settlement"]

# The payment status each kind of entry requires, and the one it leaves. None means no payment yet.
STATUS_CHANGES: dict[EntryKind, tuple[str | None, str]] = {
    "capture": (None, "CAPTURED"),
    "settlement": ("CAPTURED", "SETTLED"),
}


@dataclass(frozen=True, slots=True)
class Line:
    account: str
    side: Side
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        # An exact type check, because bool is a subclass of int.
        if type(self.amount_minor) is not int:
            raise TypeError(f"amount_minor must be an int, not {type(self.amount_minor).__name__}")
        if self.side not in ("D", "C"):
            raise ValueError(f"side must be D or C: {self.side!r}")

    @property
    def signed_minor(self) -> int:
        return self.amount_minor if self.side == "D" else -self.amount_minor


@dataclass(frozen=True, slots=True)
class Entry:
    entry_id: str
    payment_ref: str
    kind: EntryKind
    evidence_ids: tuple[str, ...]
    lines: tuple[Line, ...]

    def __post_init__(self) -> None:
        if not self.lines:
            raise ValueError(f"{self.entry_id} has no lines")
        if any(line.amount_minor <= 0 for line in self.lines):
            raise ValueError(f"{self.entry_id} has a line that is not positive")
        totals: defaultdict[str, int] = defaultdict(int)
        for line in self.lines:
            totals[line.currency] += line.signed_minor
        if any(totals.values()):
            raise ValueError(f"{self.entry_id} does not balance: {dict(totals)}")


def capture_entry(c: PaymentCaptured) -> Entry:
    return Entry(
        entry_id=f"capture:{c.payment_ref}",
        payment_ref=c.payment_ref,
        kind="capture",
        evidence_ids=(c.event_id,),
        lines=(
            Line("provider_receivable", "D", c.amount_minor, c.currency),
            Line("merchant_payable", "C", c.amount_minor, c.currency),
        ),
    )


def settlement_entry(m: Match) -> Entry:
    capture, row = m.capture, m.row
    if row.payment_ref != capture.payment_ref:
        raise ValueError(
            f"a row with reference {row.payment_ref!r} cannot settle {capture.payment_ref}"
        )
    # Debits come from the row and the credit from the capture, so a row whose amounts or currency
    # do not fit the capture cannot balance.
    debits = (
        Line("cash_in_transit", "D", row.net_minor, row.currency),
        Line("provider_fees", "D", row.fee_minor, row.currency),
    )
    return Entry(
        entry_id=f"settle:{capture.payment_ref}",
        payment_ref=capture.payment_ref,
        kind="settlement",
        evidence_ids=(capture.event_id, row.event_id),
        lines=(
            *(line for line in debits if line.amount_minor != 0),
            Line("provider_receivable", "C", capture.amount_minor, capture.currency),
        ),
    )


def trial_balance(entries: Iterable[Entry]) -> dict[tuple[str, str], int]:
    """Balance per (account, currency), with debits positive."""
    balances: defaultdict[tuple[str, str], int] = defaultdict(int)
    for entry in entries:
        for line in entry.lines:
            balances[line.account, line.currency] += line.signed_minor
    return dict(balances)
