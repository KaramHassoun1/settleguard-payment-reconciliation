"""JSON encoding of events, and of the parts of a window.

`from_json` raises ValueError for text that is not a known event or has bad values,
and TypeError for missing, extra or wrongly typed fields. `part_from_json` does the same for parts.
A date is written as YYYY-MM-DD, and read in no other form.
"""

import json
import re
from dataclasses import asdict
from datetime import date
from typing import Any

from application.parts import Part
from domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed

_TYPES: dict[str, type[Event]] = {
    "payment_captured": PaymentCaptured,
    "settlement_row": SettlementRow,
    "window_closed": WindowClosed,
}
_NAMES = {cls: name for name, cls in _TYPES.items()}
_PART = "window_part"
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def to_json(event: Event) -> str:
    return _encode(_NAMES[type(event)], event)


def from_json(text: str) -> Event:
    name, fields = _decode(text)
    if not isinstance(name, str) or name not in _TYPES:
        raise ValueError(f"unknown event type: {name!r}")
    if _TYPES[name] is WindowClosed and isinstance(fields.get("window_date"), str):
        fields["window_date"] = _to_date("window_date", fields["window_date"])
    return _TYPES[name](**fields)


def part_to_json(part: Part) -> str:
    return _encode(_PART, part)


def part_from_json(text: str) -> Part:
    name, fields = _decode(text)
    if name != _PART:
        raise ValueError(f"not a part of a window: {name!r}")
    return Part(**fields)


def _encode(name: str, value: Event | Part) -> str:
    # `default` is only asked about what JSON has no form for, which is a date.
    return json.dumps({"type": name, **asdict(value)}, default=date.isoformat, sort_keys=True)


def _decode(text: str) -> tuple[object, dict[str, Any]]:
    """The type the text names, which can be any JSON value or missing, and the other fields."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("a message must be a JSON object")
    return data.pop("type", None), data


def _to_date(field: str, text: str) -> date:
    # `fromisoformat` alone would also read 20270101 and 2027-W01-5.
    if not _DATE.fullmatch(text):
        raise ValueError(f"{field} must have the form YYYY-MM-DD: {text!r}")
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{field} is not a date: {text!r}") from error
