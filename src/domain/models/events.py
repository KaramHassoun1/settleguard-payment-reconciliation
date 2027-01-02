"""What arrives: the facts a reconciliation window is built from, new days and notices.

Amounts are integer minor units.
"""

import re
from dataclasses import dataclass
from datetime import date

from domain.models.payment_ref import is_valid_ref

CURRENCIES = frozenset({"USD", "EUR", "JPY"})

# Well inside DynamoDB's limits, 38 digits for a number, 1,024 bytes for a sort key and 400 KB for
# an item, so that every event accepted here can be stored.
MAX_AMOUNT_MINOR = 10**15
MAX_ID_BYTES = 128
MAX_REF_BYTES = 256
MAX_SUBJECT_BYTES = 200
MAX_TEXT_BYTES = 10_000

# So that counting days back from the date of a window can never leave the range of `date`.
EARLIEST_DATE = date(2000, 1, 1)

_CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _require_text(**fields: object) -> None:
    for name, value in fields.items():
        if not isinstance(value, str):
            raise TypeError(f"{name} must be a str, not {type(value).__name__}")
        try:
            value.encode()
        except UnicodeEncodeError:
            # JSON can hold half of a surrogate pair, which has no UTF-8 form.
            raise ValueError(f"{name} is not valid UTF-8: {value!r}") from None


def _require_size(limit: int, **fields: str) -> None:
    for name, value in fields.items():
        if len(value.encode()) > limit:
            raise ValueError(f"{name} is longer than {limit} bytes")


def _require_ids(event_id: str, window_id: str) -> None:
    _require_text(event_id=event_id, window_id=window_id)
    if not event_id or not window_id:
        raise ValueError("event_id and window_id must not be empty")
    _require_size(MAX_ID_BYTES, event_id=event_id, window_id=window_id)


def _require_ints(**fields: object) -> None:
    for name, value in fields.items():
        # bool is a subclass of int, but True is not an amount.
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{name} must be an int, not {type(value).__name__}")


def _require_amounts(**fields: int) -> None:
    _require_ints(**fields)
    for name, value in fields.items():
        if abs(value) > MAX_AMOUNT_MINOR:
            raise ValueError(f"{name} is beyond {MAX_AMOUNT_MINOR} minor units")


def _require_date(**fields: object) -> None:
    for name, value in fields.items():
        # datetime is a subclass of date, but has a time of day.
        if type(value) is not date:
            raise TypeError(f"{name} must be a date, not {type(value).__name__}")
        if value < EARLIEST_DATE:
            raise ValueError(f"{name} is before {EARLIEST_DATE}: {value}")


@dataclass(frozen=True, slots=True, order=True)
class Evidence:
    """Names one event behind an entry or an exception. An event ID is unique only in its window."""

    window_id: str
    event_id: str


@dataclass(frozen=True, slots=True)
class PaymentCapturedEvent:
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
        _require_amounts(amount_minor=self.amount_minor, expected_fee_minor=self.expected_fee_minor)
        if not is_valid_ref(self.payment_ref):
            raise ValueError(f"invalid payment reference: {self.payment_ref!r}")
        if self.amount_minor <= 0:
            raise ValueError("amount_minor must be positive")
        if not 0 <= self.expected_fee_minor <= self.amount_minor:
            raise ValueError("expected_fee_minor must be between 0 and amount_minor")
        if self.currency not in CURRENCIES:
            raise ValueError(f"unsupported currency: {self.currency!r}")

    @property
    def evidence(self) -> Evidence:
        return Evidence(self.window_id, self.event_id)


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
        _require_amounts(
            gross_minor=self.gross_minor, fee_minor=self.fee_minor, net_minor=self.net_minor
        )
        _require_size(MAX_REF_BYTES, payment_ref=self.payment_ref)
        if not _CURRENCY_CODE.fullmatch(self.currency):
            raise ValueError(f"currency must be three uppercase letters: {self.currency!r}")

    @property
    def evidence(self) -> Evidence:
        return Evidence(self.window_id, self.event_id)


@dataclass(frozen=True, slots=True)
class WindowClosedEvent:
    """The date of a window, and how many captures and rows it should hold."""

    event_id: str
    window_id: str
    expected_captures: int
    expected_rows: int
    window_date: date

    def __post_init__(self) -> None:
        _require_ids(self.event_id, self.window_id)
        _require_ints(expected_captures=self.expected_captures, expected_rows=self.expected_rows)
        if self.expected_captures < 0 or self.expected_rows < 0:
            raise ValueError("expected counts must not be negative")
        _require_date(window_date=self.window_date)

    @property
    def expected_counts(self) -> tuple[int, int]:
        """Captures, then rows."""
        return self.expected_captures, self.expected_rows

    def agrees_with(self, other: "WindowClosedEvent") -> bool:
        """Whether both say the same about their window. The event IDs may differ."""
        return (self.expected_counts, self.window_date) == (
            other.expected_counts,
            other.window_date,
        )


@dataclass(frozen=True, slots=True)
class DayStartedEvent:
    """A day has begun, so some payments may have waited too long by now. Belongs to no window."""

    day: date

    def __post_init__(self) -> None:
        _require_date(day=self.day)


@dataclass(frozen=True, slots=True)
class Notice:
    """A message from the provider, in plain text. Belongs to no window.

    What it says is data. Nothing in it is an instruction to the system.
    """

    notice_id: str
    notice_date: date
    subject: str
    text: str

    def __post_init__(self) -> None:
        _require_text(notice_id=self.notice_id, subject=self.subject, text=self.text)
        if not self.notice_id or not self.subject or not self.text:
            raise ValueError("notice_id, subject and text must not be empty")
        _require_size(MAX_ID_BYTES, notice_id=self.notice_id)
        _require_size(MAX_SUBJECT_BYTES, subject=self.subject)
        _require_size(MAX_TEXT_BYTES, text=self.text)
        _require_date(notice_date=self.notice_date)


Event = PaymentCapturedEvent | SettlementRow | WindowClosedEvent | DayStartedEvent | Notice
