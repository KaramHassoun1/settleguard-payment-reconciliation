"""Splitting a window by payment reference, so that a worker with a time limit can post a part.

The matcher decides each payment from the events that carry its reference and nothing else. All of
them are in the same part, so matching the parts gives the same result as matching the window.
"""

import hashlib
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass

from domain.models.events import MAX_ID_BYTES, WindowClosedEvent

# Every reference hashes to one of these, and a part is a range of them.
BUCKETS = 65_536
FACTS_PER_PART = 10_000


def calculate_bucket(payment_ref: str) -> int:
    """The same for every worker and version, because stored facts carry it."""
    return int.from_bytes(hashlib.sha256(payment_ref.encode()).digest()[:2])


@dataclass(frozen=True, slots=True)
class WindowPart:
    """One of the `count` parts of a window, numbered from 0."""

    window_id: str
    index: int
    count: int

    def __post_init__(self) -> None:
        _require_window_id(self.window_id)
        _require_int("index", self.index)
        _require_int("count", self.count)
        if not 1 <= self.count <= BUCKETS:
            raise ValueError(f"count must be between 1 and {BUCKETS}: {self.count}")
        if not 0 <= self.index < self.count:
            raise ValueError(f"index must be between 0 and {self.count - 1}: {self.index}")

    @property
    def buckets(self) -> tuple[int, int]:
        """The first and the last bucket, both included."""
        first = self.index * BUCKETS // self.count
        return first, (self.index + 1) * BUCKETS // self.count - 1

    def holds(self, payment_ref: str) -> bool:
        first, last = self.buckets
        return first <= calculate_bucket(payment_ref) <= last


def split_window(
    event: WindowClosedEvent, facts_per_part: int = FACTS_PER_PART
) -> list[WindowPart]:
    """Every part of the window. Sizes vary, because the facts of a reference stay together."""
    require_facts_per_part(facts_per_part)
    facts = sum(event.expected_counts)
    # Rounded up in integers, as the expected counts have no upper limit.
    count = min(BUCKETS, max(1, -(-facts // facts_per_part)))
    return [WindowPart(event.window_id, index, count) for index in range(count)]


def has_all_parts(parts: Collection[WindowPart]) -> bool:
    """Whether these parts of one window are all of it.

    Expects the parts of a single window, as `list_posted_parts` returns them, and raises
    ValueError for those of more. They can be of several splits, if the size of a part was changed
    in between. The parts of one split do not complete another.
    """
    windows = {part.window_id for part in parts}
    if len(windows) > 1:
        raise ValueError(f"parts of more than one window: {', '.join(sorted(windows))}")
    found = Counter(part.count for part in set(parts))
    return any(number == count for count, number in found.items())


def require_facts_per_part(facts_per_part: int) -> None:
    """For a caller that wants to refuse the size before it has a window to split."""
    if facts_per_part < 1:
        raise ValueError(f"facts_per_part must be at least 1: {facts_per_part}")


def _require_window_id(window_id: object) -> None:
    """The rules that an event has for its window ID."""
    if not isinstance(window_id, str):
        raise TypeError(f"window_id must be a str, not {type(window_id).__name__}")
    try:
        size = len(window_id.encode())
    except UnicodeEncodeError:
        raise ValueError(f"window_id is not valid UTF-8: {window_id!r}") from None
    if not 1 <= size <= MAX_ID_BYTES:
        raise ValueError(f"window_id must be between 1 and {MAX_ID_BYTES} bytes, not {size}")


def _require_int(name: str, value: object) -> None:
    # bool is a subclass of int, but True is not a number of parts.
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
