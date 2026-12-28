"""JSON encoding of events, and of the parts of a window.

`from_json` raises ValueError for text that is not a known event or has bad values,
and TypeError for missing, extra or wrongly typed fields. `part_from_json` does the same for parts.
"""

import json
from dataclasses import asdict
from typing import Any

from settleguard.application.parts import Part
from settleguard.domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed

_TYPES: dict[str, type[Event]] = {
    "payment_captured": PaymentCaptured,
    "settlement_row": SettlementRow,
    "window_closed": WindowClosed,
}
_NAMES = {cls: name for name, cls in _TYPES.items()}
_PART = "window_part"


def to_json(event: Event) -> str:
    return _encode(_NAMES[type(event)], event)


def from_json(text: str) -> Event:
    name, fields = _decode(text)
    if not isinstance(name, str) or name not in _TYPES:
        raise ValueError(f"unknown event type: {name!r}")
    return _TYPES[name](**fields)


def part_to_json(part: Part) -> str:
    return _encode(_PART, part)


def part_from_json(text: str) -> Part:
    name, fields = _decode(text)
    if name != _PART:
        raise ValueError(f"not a part of a window: {name!r}")
    return Part(**fields)


def _encode(name: str, value: Event | Part) -> str:
    return json.dumps({"type": name, **asdict(value)}, sort_keys=True)


def _decode(text: str) -> tuple[object, dict[str, Any]]:
    """The type the text names, which can be any JSON value or missing, and the other fields."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("a message must be a JSON object")
    return data.pop("type", None), data
