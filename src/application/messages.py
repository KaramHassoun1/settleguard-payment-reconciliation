"""Our rule for the text that a message can carry, and the dead letters built from it."""

import re

from application.ports import OutgoingMessage

# Below 1 MiB, which the queues we use allow for the body and the attributes together, so that
# there is room for the attributes.
MAX_BODY_BYTES = 1_000_000
MAX_ATTRIBUTE_CHARS = 1_000
# The name of the attribute that says why a message is a dead letter.
REASON = "reason"

_MAX_ESCAPED_BODY_CHARS = 100_000
_CUT = "..."
# Every character outside those that XML 1.0 allows. Some queues accept no others.
_REFUSED = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def can_carry(text: str) -> bool:
    """Whether a queue takes the text as the body of a message."""
    # The characters first: half of a surrogate pair cannot be encoded to measure it.
    return not _REFUSED.search(text) and len(text.encode()) <= MAX_BODY_BYTES


def escape(text: str, limit: int) -> str:
    """The text with every character a queue refuses written as a backslash escape.

    At most `limit` characters, which end in `...` if something was cut.
    """
    escaped = _REFUSED.sub(lambda found: found[0].encode("unicode_escape").decode(), text)
    if len(escaped) <= limit:
        return escaped
    return escaped[: limit - len(_CUT)] + _CUT


def dead_letter(body: str, reason: str, **details: str) -> OutgoingMessage:
    """A message that sets a body aside, whatever text the body, reason and details hold."""
    if not can_carry(body):
        body = escape(body, _MAX_ESCAPED_BODY_CHARS)
    attributes = {REASON: reason, **details}
    return OutgoingMessage(
        body,
        attributes={
            # An empty attribute says nothing, and a queue can refuse it.
            name: escape(value, MAX_ATTRIBUTE_CHARS)
            for name, value in attributes.items()
            if value
        },
    )
