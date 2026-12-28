import json

import pytest

from settleguard.application.codec import from_json, part_from_json, part_to_json, to_json
from settleguard.application.parts import Part
from settleguard.domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.refs import make_ref

EVENTS: list[Event] = [
    PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30),
    SettlementRow("r1", "w1", "PAY-garbled", -1000, 0, -1000, "GBP"),
    WindowClosed("x1", "w1", 1, 1),
]


@pytest.mark.parametrize("event", EVENTS)
def test_round_trip(event: Event) -> None:
    assert from_json(to_json(event)) == event


def test_json_names_the_type_and_sorts_keys() -> None:
    assert to_json(WindowClosed("x1", "w1", 2, 3)) == (
        '{"event_id": "x1", "expected_captures": 2, "expected_rows": 3, '
        '"type": "window_closed", "window_id": "w1"}'
    )


def test_json_float_is_rejected() -> None:
    text = to_json(PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30))
    with pytest.raises(TypeError):
        from_json(text.replace("1000", "1000.0"))


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"type": "refund"}'])
def test_unreadable_messages_raise_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        from_json(text)


@pytest.mark.parametrize("change", [{"extra": 1}, {"window_id": None}])
def test_wrong_fields_raise_type_error(change: dict[str, object]) -> None:
    data = json.loads(to_json(WindowClosed("x1", "w1", 1, 1)))
    with pytest.raises(TypeError):
        from_json(json.dumps(data | change))


# Parts of a window

PART = Part("w1", 2, 40)


def test_a_part_survives_a_round_trip() -> None:
    assert part_from_json(part_to_json(PART)) == PART


def test_the_json_of_a_part_names_the_type_and_sorts_keys() -> None:
    assert part_to_json(PART) == (
        '{"count": 40, "index": 2, "type": "window_part", "window_id": "w1"}'
    )


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"type": "refund"}', to_json(EVENTS[2])])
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
        from_json(part_to_json(PART))
