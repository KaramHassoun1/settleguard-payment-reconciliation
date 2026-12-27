"""The facts a reconciliation window is built from. Amounts are integer minor units."""

import re
from dataclasses import dataclass

from settleguard.domain.refs import is_valid_ref

CURRENCIES = frozenset({"USD", "EUR", "JPY"})

_CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _require_text(**fields: object) -> None:
    for name, value in fields.items():
        if not isinstance(value, str):
            raise TypeError(f"{name} must be a str, not {type(value).__name__}")


def _require_ids(event_id: object, window_id: object) -> None:
    _require_text(event_id=event_id, window_id=window_id)
    if not event_id or not window_id:
        raise ValueError("event_id and window_id must not be empty")


def _require_ints(**fields: object) -> None:
    for name, value in fields.items():
        # bool is a subclass of int, but True is not an amount.
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{name} must be an int, not {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class PaymentCaptured:
    """A payment in our own books. Trusted, so validated strictly."""

    event_id: str
    window_id: str
    payment_ref: str
    amount_minor: int
    currency: str
    expected_fee_minor: int

    def __post_init__(self) -> None:
        _require_ids(self.event_id, self.window_id)
        _require_text(payment_ref=self.payment_ref, currency=self.currency)
        _require_ints(amount_minor=self.amount_minor, expected_fee_minor=self.expected_fee_minor)
        if not is_valid_ref(self.payment_ref):
            raise ValueError(f"invalid payment reference: {self.payment_ref!r}")
        if self.amount_minor <= 0:
            raise ValueError("amount_minor must be positive")
        if not 0 <= self.expected_fee_minor <= self.amount_minor:
            raise ValueError("expected_fee_minor must be between 0 and amount_minor")
        if self.currency not in CURRENCIES:
            raise ValueError(f"unsupported currency: {self.currency!r}")


@dataclass(frozen=True, slots=True)
class SettlementRow:
    """The provider's claim. Wrong values are kept for the matcher to report."""

    event_id: str
    window_id: str
    payment_ref: str
    gross_minor: int
    fee_minor: int
    net_minor: int
    currency: str

    def __post_init__(self) -> None:
        _require_ids(self.event_id, self.window_id)
        _require_text(payment_ref=self.payment_ref, currency=self.currency)
        _require_ints(
            gross_minor=self.gross_minor, fee_minor=self.fee_minor, net_minor=self.net_minor
        )
        if not _CURRENCY_CODE.fullmatch(self.currency):
            raise ValueError(f"currency must be three uppercase letters: {self.currency!r}")


@dataclass(frozen=True, slots=True)
class WindowClosed:
    """How many captures and rows a window should hold."""

    event_id: str
    window_id: str
    expected_captures: int
    expected_rows: int

    def __post_init__(self) -> None:
        _require_ids(self.event_id, self.window_id)
        _require_ints(expected_captures=self.expected_captures, expected_rows=self.expected_rows)
        if self.expected_captures < 0 or self.expected_rows < 0:
            raise ValueError("expected counts must not be negative")

    @property
    def expected_counts(self) -> tuple[int, int]:
        """Captures, then rows."""
        return self.expected_captures, self.expected_rows


Event = PaymentCaptured | SettlementRow | WindowClosed
