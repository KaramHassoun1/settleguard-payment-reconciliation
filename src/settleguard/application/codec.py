"""JSON encoding of events.

`from_json` raises ValueError for text that is not a known event or has bad values,
and TypeError for missing, extra or wrongly typed fields.
"""

import json
from dataclasses import asdict

from settleguard.domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed

_TYPES: dict[str, type[Event]] = {
    "payment_captured": PaymentCaptured,
    "settlement_row": SettlementRow,
    "window_closed": WindowClosed,
}
_NAMES = {cls: name for name, cls in _TYPES.items()}


def to_json(event: Event) -> str:
    return json.dumps({"type": _NAMES[type(event)], **asdict(event)}, sort_keys=True)


def from_json(text: str) -> Event:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("an event must be a JSON object")
    name = data.pop("type", None)
    if not isinstance(name, str) or name not in _TYPES:
        raise ValueError(f"unknown event type: {name!r}")
    return _TYPES[name](**data)
