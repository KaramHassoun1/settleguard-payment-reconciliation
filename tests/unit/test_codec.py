import json
from datetime import date

import pytest

from domain.models.events import (
    DayStartedEvent,
    Event,
    Notice,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.message_codec import (
    event_from_json,
    event_to_json,
    part_from_json,
    part_to_json,
    section_to_json,
    work_from_json,
)
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import WaitingSection
from domain.models.window_part import WindowPart
from tests.fakes import WINDOW_DATE

EVENTS: list[Event] = [
    PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30),
    SettlementRow("r1", "w1", "PAY-garbled", -1000, 0, -1000, "GBP"),
    WindowClosedEvent("x1", "w1", 1, 1, WINDOW_DATE),
    DayStartedEvent(date(2027, 1, 8)),
    Notice("N-12", date(2027, 1, 1), "New fee", "Für EUR gilt:\n3,1 % + 0,30"),
]


@pytest.mark.parametrize("event", EVENTS)
def test_round_trip(event: Event) -> None:
    assert event_from_json(event_to_json(event)) == event


def test_json_names_the_type_and_sorts_keys() -> None:
    assert event_to_json(WindowClosedEvent("x1", "w1", 2, 3, WINDOW_DATE)) == (
        '{"event_id": "x1", "expected_captures": 2, "expected_rows": 3, '
        '"type": "window_closed", "window_date": "2027-01-01", "window_id": "w1"}'
    )


def test_json_float_is_rejected() -> None:
    text = event_to_json(PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30))
    with pytest.raises(TypeError):
        event_from_json(text.replace("1000", "1000.0"))


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"type": "refund"}'])
def test_unreadable_messages_raise_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        event_from_json(text)


@pytest.mark.parametrize("change", [{"extra": 1}, {"window_id": None}])
def test_wrong_fields_raise_type_error(change: dict[str, object]) -> None:
    data = json.loads(event_to_json(WindowClosedEvent("x1", "w1", 1, 1, WINDOW_DATE)))
    with pytest.raises(TypeError):
        event_from_json(json.dumps(data | change))


@pytest.mark.parametrize(
    "value", ["20270101", "2027-W01-5", "2027-02-30", "2027-01-01T00:00:00", "", "1999-12-31"]
)
def test_a_window_date_in_another_form_raises_value_error(value: str) -> None:
    data = json.loads(event_to_json(EVENTS[2]))
    with pytest.raises(ValueError, match="window_date"):
        event_from_json(json.dumps(data | {"window_date": value}))


@pytest.mark.parametrize("value", [20270101, None])
def test_a_window_date_that_is_not_text_raises_type_error(value: object) -> None:
    data = json.loads(event_to_json(EVENTS[2]))
    with pytest.raises(TypeError, match="window_date"):
        event_from_json(json.dumps(data | {"window_date": value}))


def test_a_window_without_a_date_raises_type_error() -> None:
    data = json.loads(event_to_json(EVENTS[2]))
    del data["window_date"]
    with pytest.raises(TypeError, match="window_date"):
        event_from_json(json.dumps(data))


# Days


def day_json(value: object) -> str:
    return json.dumps({"type": "day_started", "day": value})


def test_the_json_of_a_day_names_the_type_and_the_date() -> None:
    assert (
        event_to_json(DayStartedEvent(date(2027, 1, 8)))
        == '{"day": "2027-01-08", "type": "day_started"}'
    )


@pytest.mark.parametrize(
    "value", ["2027-01-08", "2027-01-08T00:00:00Z", "2027-01-08T06:00:00Z", "2027-01-08T23:59:59Z"]
)
def test_a_day_is_a_date_or_a_time_in_utc(value: str) -> None:
    assert event_from_json(day_json(value)) == DayStartedEvent(date(2027, 1, 8))


@pytest.mark.parametrize(
    "value",
    [
        "08.01.2027",
        "20270108",
        "2027-02-30",
        "2027-01-08T06:00:00",
        "2027-01-08T06:00:00+02:00",
        "2027-01-08T06:00:00+00:00",
        "2027-01-08T06:00:00z",
        "2027-01-08 06:00:00Z",
        "2027-01-08T06:00Z",
        "2027-01-08T25:00:00Z",
        "2027-02-30T06:00:00Z",
        "2027-01-08T06:00:00Z\n",
        "1999-12-31",
        "1999-12-31T06:00:00Z",
        "",
    ],
)
def test_a_day_in_another_form_raises_value_error(value: str) -> None:
    with pytest.raises(ValueError, match=r"^day "):
        event_from_json(day_json(value))


def test_the_reason_for_a_refused_day_names_both_forms() -> None:
    # A time with an offset has the date in front, so naming only that form would mislead.
    with pytest.raises(
        ValueError, match=r"^day must have the form YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ:"
    ):
        event_from_json(day_json("2027-01-08T06:00:00+02:00"))


@pytest.mark.parametrize("value", [20270108, None, ["2027-01-08"]])
def test_a_day_that_is_not_text_raises_type_error(value: object) -> None:
    with pytest.raises(TypeError, match=r"^day "):
        event_from_json(day_json(value))


def test_a_day_message_without_a_day_or_with_more_raises_type_error() -> None:
    with pytest.raises(TypeError, match="'day'"):
        event_from_json('{"type": "day_started"}')
    with pytest.raises(TypeError, match="'event_id'"):
        event_from_json('{"type": "day_started", "day": "2027-01-08", "event_id": "d1"}')


def test_a_window_date_is_a_date_without_a_time() -> None:
    # Only the schedule of the day message adds one.
    data = json.loads(event_to_json(EVENTS[2]))
    with pytest.raises(ValueError, match="window_date"):
        event_from_json(json.dumps(data | {"window_date": "2027-01-01T06:00:00Z"}))


# Notices


def notice_json(**change: object) -> str:
    fields = {
        "notice_id": "N-12",
        "notice_date": "2027-01-01",
        "subject": "New fee",
        "text": "3.1%",
    }
    return json.dumps({"type": "notice", **fields, **change})


def test_the_json_of_a_notice_names_the_type_and_sorts_keys() -> None:
    assert event_to_json(Notice("N-12", date(2027, 1, 1), "New fee", "3.1%")) == (
        '{"notice_date": "2027-01-01", "notice_id": "N-12", "subject": "New fee", '
        '"text": "3.1%", "type": "notice"}'
    )
    assert event_from_json(notice_json()) == Notice("N-12", date(2027, 1, 1), "New fee", "3.1%")


@pytest.mark.parametrize("field", ["notice_id", "notice_date", "subject", "text"])
def test_a_notice_with_a_missing_field_raises_type_error(field: str) -> None:
    data = json.loads(notice_json())
    del data[field]
    with pytest.raises(TypeError, match=f"'{field}'"):
        event_from_json(json.dumps(data))


def test_a_notice_belongs_to_no_window() -> None:
    with pytest.raises(TypeError, match="'window_id'"):
        event_from_json(notice_json(window_id="w1"))


@pytest.mark.parametrize(
    "value", ["20270101", "2027-02-30", "2027-01-01T06:00:00Z", "", "1999-12-31"]
)
def test_a_notice_date_in_another_form_raises_value_error(value: str) -> None:
    with pytest.raises(ValueError, match="notice_date"):
        event_from_json(notice_json(notice_date=value))


@pytest.mark.parametrize("value", [20270101, None])
def test_a_notice_date_that_is_not_text_raises_type_error(value: object) -> None:
    with pytest.raises(TypeError, match="notice_date"):
        event_from_json(notice_json(notice_date=value))


# Sections of the waiting list


def test_the_json_of_a_section_names_the_type_and_sorts_keys() -> None:
    assert section_to_json(WaitingSection(date(2027, 1, 8), 0)) == (
        '{"day": "2027-01-08", "index": 0, "type": "waiting_section"}'
    )


def test_a_section_is_not_an_event() -> None:
    with pytest.raises(ValueError):
        event_from_json(section_to_json(WaitingSection(date(2027, 1, 8), 0)))


# Parts of a window

PART = WindowPart("w1", 2, 40)


def test_a_part_survives_a_round_trip() -> None:
    assert part_from_json(part_to_json(PART)) == PART


def test_the_json_of_a_part_names_the_type_and_sorts_keys() -> None:
    assert part_to_json(PART) == (
        '{"count": 40, "index": 2, "type": "window_part", "window_id": "w1"}'
    )


@pytest.mark.parametrize(
    "text", ["not json", "[]", "{}", '{"type": "refund"}', event_to_json(EVENTS[2])]
)
def test_text_that_is_not_a_part_raises_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        part_from_json(text)


@pytest.mark.parametrize(
    "change", [{"index": 40}, {"count": 0}, {"window_id": ""}, {"window_id": "\ud800"}]
)
def test_a_part_with_bad_values_raises_value_error(change: dict[str, object]) -> None:
    data = json.loads(part_to_json(PART))
    with pytest.raises(ValueError):
        part_from_json(json.dumps(data | change))


@pytest.mark.parametrize(
    "change", [{"extra": 1}, {"window_id": None}, {"index": 2.0}, {"count": True}]
)
def test_a_part_with_wrong_fields_raises_type_error(change: dict[str, object]) -> None:
    data = json.loads(part_to_json(PART))
    with pytest.raises(TypeError):
        part_from_json(json.dumps(data | change))


def test_a_part_with_a_missing_field_raises_type_error() -> None:
    with pytest.raises(TypeError):
        part_from_json('{"type": "window_part", "window_id": "w1", "index": 2}')


def test_a_part_is_not_an_event() -> None:
    with pytest.raises(ValueError):
        event_from_json(part_to_json(PART))


# What the parts queue holds


@pytest.mark.parametrize("work", [PART, WaitingSection(date(2027, 1, 8), 15)])
def test_work_is_read_back_as_what_was_sent(work: WindowPart | WaitingSection) -> None:
    text = part_to_json(work) if isinstance(work, WindowPart) else section_to_json(work)
    assert work_from_json(text) == work


@pytest.mark.parametrize(
    "text", ["not json", "[]", "{}", '{"type": "refund"}', event_to_json(EVENTS[2])]
)
def test_text_that_is_not_work_raises_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        work_from_json(text)


def section_json(**change: object) -> str:
    return json.dumps(json.loads(section_to_json(WaitingSection(date(2027, 1, 8), 2))) | change)


@pytest.mark.parametrize("index", [None, 2.0, True, "2"])
def test_a_section_index_that_is_not_a_whole_number_raises_type_error(index: object) -> None:
    with pytest.raises(TypeError, match=r"^index must be an int"):
        work_from_json(section_json(index=index))


@pytest.mark.parametrize("index", [-1, 16])
def test_a_section_index_out_of_range_raises_value_error(index: int) -> None:
    with pytest.raises(ValueError, match=r"^index must be between 0 and 15"):
        work_from_json(section_json(index=index))


@pytest.mark.parametrize("day", [None, 20270108, True, ["2027-01-08"]])
def test_a_section_day_that_is_not_text_raises_type_error(day: object) -> None:
    with pytest.raises(TypeError, match=r"^day must be a date"):
        work_from_json(section_json(day=day))


# A time is only for the day message, which the schedule writes. A date before 2000 is refused as
# in every event, and the first dates of all would leave no date to count back to.
@pytest.mark.parametrize(
    "day", ["2027-01-08T06:00:00Z", "20270108", "2027-02-30", "", "1999-12-31", "0001-01-01"]
)
def test_a_section_day_that_is_not_a_plain_date_raises_value_error(day: str) -> None:
    with pytest.raises(ValueError, match=r"^day "):
        work_from_json(section_json(day=day))


def test_a_section_without_a_day_raises_type_error() -> None:
    with pytest.raises(TypeError, match="'day'"):
        work_from_json('{"type": "waiting_section", "index": 2}')
