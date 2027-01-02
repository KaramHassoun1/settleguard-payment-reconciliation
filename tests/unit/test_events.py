from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime
from typing import Any

import pytest

from domain.models.events import (
    MAX_AMOUNT_MINOR,
    MAX_ID_BYTES,
    MAX_REF_BYTES,
    MAX_SUBJECT_BYTES,
    MAX_TEXT_BYTES,
    DayStartedEvent,
    Notice,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.payment_ref import make_ref
from tests.fakes import WINDOW_DATE

REF = make_ref(1)


def capture(**changes: Any) -> PaymentCapturedEvent:
    fields: dict[str, Any] = {
        "event_id": "c1",
        "window_id": "w1",
        "payment_ref": REF,
        "amount_minor": 1000,
        "currency": "USD",
        "expected_fee_minor": 30,
    }
    return PaymentCapturedEvent(**(fields | changes))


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


def close(**changes: Any) -> WindowClosedEvent:
    fields: dict[str, Any] = {
        "event_id": "x1",
        "window_id": "w1",
        "expected_captures": 1,
        "expected_rows": 1,
        "window_date": WINDOW_DATE,
    }
    return WindowClosedEvent(**(fields | changes))


def notice(**changes: Any) -> Notice:
    fields: dict[str, Any] = {
        "notice_id": "N-12",
        "notice_date": date(2027, 1, 1),
        "subject": "New fee",
        "text": "From 1 January the fee for EUR is 3.1% + 0.30.",
    }
    return Notice(**(fields | changes))


@pytest.mark.parametrize("bad", [10.0, True, "10", None])
def test_money_must_be_int(bad: Any) -> None:
    with pytest.raises(TypeError):
        PaymentCapturedEvent("c1", "w1", make_ref(1), bad, "USD", 0)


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
        *((notice, field) for field in ("notice_id", "subject", "text")),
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


@pytest.mark.parametrize("field", ["notice_id", "subject", "text"])
def test_nothing_in_a_notice_may_be_empty(field: str) -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        notice(**{field: ""})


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


def test_the_limits_are_the_documented_ones() -> None:
    assert (MAX_AMOUNT_MINOR, MAX_ID_BYTES, MAX_REF_BYTES) == (10**15, 128, 256)
    assert (MAX_SUBJECT_BYTES, MAX_TEXT_BYTES) == (200, 10_000)


def test_capture_amounts_are_limited() -> None:
    limit = MAX_AMOUNT_MINOR
    assert capture(amount_minor=limit, expected_fee_minor=limit).expected_fee_minor == limit
    with pytest.raises(ValueError, match="amount_minor"):
        capture(amount_minor=limit + 1)
    with pytest.raises(ValueError, match="expected_fee_minor"):
        capture(amount_minor=limit, expected_fee_minor=limit + 1)


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("field", ["gross_minor", "fee_minor", "net_minor"])
def test_row_amounts_are_limited_in_both_directions(field: str, sign: int) -> None:
    assert getattr(row(**{field: sign * MAX_AMOUNT_MINOR}), field) == sign * MAX_AMOUNT_MINOR
    with pytest.raises(ValueError, match=field):
        row(**{field: sign * (MAX_AMOUNT_MINOR + 1)})


@pytest.mark.parametrize(
    ("build", "field", "limit"),
    [
        *((build, "event_id", MAX_ID_BYTES) for build in (capture, row, close)),
        *((build, "window_id", MAX_ID_BYTES) for build in (capture, row, close)),
        (row, "payment_ref", MAX_REF_BYTES),
        (notice, "notice_id", MAX_ID_BYTES),
        (notice, "subject", MAX_SUBJECT_BYTES),
        (notice, "text", MAX_TEXT_BYTES),
    ],
)
def test_text_is_limited_in_utf8_bytes(build: Any, field: str, limit: int) -> None:
    # Two bytes per character, so counting characters would let twice as much through.
    longest = "\u00e9" * (limit // 2)
    assert getattr(build(**{field: longest}), field) == longest
    with pytest.raises(ValueError, match=field):
        build(**{field: longest + "x"})


@pytest.mark.parametrize(
    ("build", "field"),
    [
        *((build, "event_id") for build in (capture, row, close)),
        *((build, "window_id") for build in (capture, row, close)),
        *((build, "payment_ref") for build in (capture, row)),
        *((build, "currency") for build in (capture, row)),
        *((notice, field) for field in ("notice_id", "subject", "text")),
    ],
)
def test_text_must_be_valid_utf8(build: Any, field: str) -> None:
    with pytest.raises(ValueError, match=f"{field} is not valid UTF-8"):
        build(**{field: "x\ud800"})


def test_empty_window_can_be_closed() -> None:
    assert close(expected_captures=0, expected_rows=0).expected_rows == 0


@pytest.mark.parametrize(
    ("value", "error"),
    [
        # A datetime is a date to isinstance.
        (datetime(2027, 1, 1, tzinfo=UTC), TypeError),
        ("2027-01-01", TypeError),
        (None, TypeError),
        (date(1999, 12, 31), ValueError),
    ],
)
def test_a_window_a_day_and_a_notice_need_a_plain_date_from_2000_on(
    value: Any, error: type[Exception]
) -> None:
    with pytest.raises(error, match="window_date"):
        close(window_date=value)
    with pytest.raises(error, match=r"^day "):
        DayStartedEvent(value)
    with pytest.raises(error, match="notice_date"):
        notice(notice_date=value)


def test_the_earliest_date_is_the_first_day_of_2000() -> None:
    assert close(window_date=date(2000, 1, 1)).window_date == date(2000, 1, 1)
    assert DayStartedEvent(date(2000, 1, 1)).day == date(2000, 1, 1)
    assert notice(notice_date=date(2000, 1, 1)).notice_date == date(2000, 1, 1)


@pytest.mark.parametrize("event", [capture(), row(), close()])
def test_events_are_immutable(
    event: PaymentCapturedEvent | SettlementRow | WindowClosedEvent,
) -> None:
    with pytest.raises(FrozenInstanceError):
        event.event_id = "other"  # type: ignore[misc]
