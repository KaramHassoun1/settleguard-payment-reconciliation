from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.refs import make_ref

REF = make_ref(1)


def capture(**changes: Any) -> PaymentCaptured:
    fields: dict[str, Any] = {
        "event_id": "c1",
        "window_id": "w1",
        "payment_ref": REF,
        "amount_minor": 1000,
        "currency": "USD",
        "expected_fee_minor": 30,
    }
    return PaymentCaptured(**(fields | changes))


def row(**changes: Any) -> SettlementRow:
    fields: dict[str, Any] = {
        "event_id": "r1",
        "window_id": "w1",
        "payment_ref": REF,
        "gross_minor": 1000,
        "fee_minor": 30,
        "net_minor": 970,
        "currency": "USD",
    }
    return SettlementRow(**(fields | changes))


def close(**changes: Any) -> WindowClosed:
    fields: dict[str, Any] = {
        "event_id": "x1",
        "window_id": "w1",
        "expected_captures": 1,
        "expected_rows": 1,
    }
    return WindowClosed(**(fields | changes))


@pytest.mark.parametrize("bad", [10.0, True, "10", None])
def test_money_must_be_int(bad: Any) -> None:
    with pytest.raises(TypeError):
        PaymentCaptured("c1", "w1", make_ref(1), bad, "USD", 0)


@pytest.mark.parametrize("bad", [10.0, True, "10", None])
@pytest.mark.parametrize(
    ("build", "field"),
    [
        (capture, "expected_fee_minor"),
        (row, "gross_minor"),
        (row, "fee_minor"),
        (row, "net_minor"),
        (close, "expected_captures"),
        (close, "expected_rows"),
    ],
)
def test_every_amount_and_count_must_be_int(build: Any, field: str, bad: Any) -> None:
    with pytest.raises(TypeError):
        build(**{field: bad})


@pytest.mark.parametrize(
    ("build", "field"),
    [
        (capture, "event_id"),
        (capture, "window_id"),
        (capture, "payment_ref"),
        (capture, "currency"),
        (row, "payment_ref"),
        (row, "currency"),
        (close, "event_id"),
    ],
)
def test_text_fields_must_be_str(build: Any, field: str) -> None:
    with pytest.raises(TypeError):
        build(**{field: 7})


@pytest.mark.parametrize("build", [capture, row, close])
@pytest.mark.parametrize("field", ["event_id", "window_id"])
def test_ids_must_not_be_empty(build: Any, field: str) -> None:
    with pytest.raises(ValueError):
        build(**{field: ""})


@pytest.mark.parametrize(
    "changes",
    [
        {"payment_ref": "PAY-0000000001-00"},
        {"amount_minor": 0, "expected_fee_minor": 0},
        {"amount_minor": -1000, "expected_fee_minor": 0},
        {"expected_fee_minor": -1},
        {"expected_fee_minor": 1001},
        {"currency": "GBP"},
    ],
)
def test_capture_rejects_bad_values(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        capture(**changes)


@pytest.mark.parametrize("fee", [0, 1000])
def test_capture_fee_may_be_zero_up_to_the_amount(fee: int) -> None:
    assert capture(expected_fee_minor=fee).expected_fee_minor == fee


@pytest.mark.parametrize("currency", ["USD", "EUR", "JPY"])
def test_capture_accepts_supported_currencies(currency: str) -> None:
    assert capture(currency=currency).currency == currency


def test_row_keeps_whatever_the_provider_claims() -> None:
    claimed = row(
        payment_ref="PAY-garbled", gross_minor=-1000, fee_minor=-5, net_minor=-995, currency="GBP"
    )
    assert (claimed.payment_ref, claimed.gross_minor, claimed.currency) == (
        "PAY-garbled",
        -1000,
        "GBP",
    )


@pytest.mark.parametrize("currency", ["", "US", "USDD", "usd", "U5D", "\u00c9UR"])
def test_row_currency_must_be_three_uppercase_letters(currency: str) -> None:
    with pytest.raises(ValueError):
        row(currency=currency)


@pytest.mark.parametrize("field", ["expected_captures", "expected_rows"])
def test_close_counts_must_not_be_negative(field: str) -> None:
    with pytest.raises(ValueError):
        close(**{field: -1})


def test_empty_window_can_be_closed() -> None:
    assert close(expected_captures=0, expected_rows=0).expected_rows == 0


@pytest.mark.parametrize("event", [capture(), row(), close()])
def test_events_are_immutable(event: PaymentCaptured | SettlementRow | WindowClosed) -> None:
    with pytest.raises(FrozenInstanceError):
        event.event_id = "other"  # type: ignore[misc]
