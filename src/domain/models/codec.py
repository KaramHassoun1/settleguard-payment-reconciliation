"""JSON encoding of events, of the parts of a window, and of the sections of the waiting list.

`from_json` raises ValueError for text that is not a known event or has bad values,
and TypeError for missing, extra or wrongly typed fields. `part_from_json` does the same for parts,
and `work_from_json` for what a queue of parts holds: parts and sections.
A date is written as YYYY-MM-DD, and read in no other form, except for the day of a day message.
"""

import json
import re
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from domain.models.events import (
    DayStarted,
    Event,
    Notice,
    PaymentCaptured,
    SettlementRow,
    WindowClosed,
)
from domain.models.parts import Part
from domain.models.waiting import Section

_TYPES: dict[str, type[Event]] = {
    "payment_captured": PaymentCaptured,
    "settlement_row": SettlementRow,
    "window_closed": WindowClosed,
    "day_started": DayStarted,
    "notice": Notice,
}
_NAMES = {cls: name for name, cls in _TYPES.items()}
_PART = "window_part"
_SECTION = "waiting_section"
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UTC_TIME = re.compile(rf"{_DATE.pattern}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}Z")


def to_json(event: Event) -> str:
    return _encode(_NAMES[type(event)], event)


def from_json(text: str) -> Event:
    name, fields = _decode(text)
    if not isinstance(name, str) or name not in _TYPES:
        raise ValueError(f"unknown event type: {name!r}")
    if _TYPES[name] is WindowClosed and isinstance(fields.get("window_date"), str):
        fields["window_date"] = _to_date("window_date", fields["window_date"])
    if _TYPES[name] is DayStarted and isinstance(fields.get("day"), str):
        fields["day"] = _to_day("day", fields["day"])
    if _TYPES[name] is Notice and isinstance(fields.get("notice_date"), str):
        fields["notice_date"] = _to_date("notice_date", fields["notice_date"])
    return _TYPES[name](**fields)


def part_to_json(part: Part) -> str:
    return _encode(_PART, part)


def part_from_json(text: str) -> Part:
    name, fields = _decode(text)
    if name != _PART:
        raise ValueError(f"not a part of a window: {name!r}")
    return Part(**fields)


def section_to_json(section: Section) -> str:
    return _encode(_SECTION, section)


def work_from_json(text: str) -> Part | Section:
    """What the parts queue holds: a part of a window, or a section of the waiting list."""
    name, fields = _decode(text)
    if name == _PART:
        return Part(**fields)
    if name == _SECTION:
        if isinstance(fields.get("day"), str):
            fields["day"] = _to_date("day", fields["day"])
        return Section(**fields)
    raise ValueError(f"not a part of a window or a section of the waiting list: {name!r}")


def _encode(name: str, value: Event | Part | Section) -> str:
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


def _to_day(field: str, text: str) -> date:
    """A date, or the date of a time in UTC, because a schedule on AWS can insert only a time."""
    if not _UTC_TIME.fullmatch(text):
        if not _DATE.fullmatch(text):
            forms = "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"
            raise ValueError(f"{field} must have the form {forms}: {text!r}")
        return _to_date(field, text)
    try:
        return datetime.fromisoformat(text).date()
    except ValueError as error:
        raise ValueError(f"{field} is not a time: {text!r}") from error
