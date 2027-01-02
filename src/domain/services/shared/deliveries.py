"""What can become of one delivered message, and the rules that every consumer shares.

Whatever has to be sent is sent before an Outcome is returned, and the caller acknowledges the
message only after that. A stop in between repeats a message and never loses one. An error that
passes through leaves the message unacknowledged.
"""

from collections.abc import Callable
from enum import StrEnum, auto

from domain.models.errors import FactConflict, LateFact, PostingConflict, WindowOverflow


class Outcome(StrEnum):
    DONE = auto()
    WAITING = auto()
    DEAD_LETTERED = auto()


class UnreadableMessage(Exception):
    """The body is not a valid message of the kind expected."""


# Trying again cannot help with these, so a consumer should set the message aside. Any other error
# may pass, or is a bug, so the message has to be kept.
PERMANENT_ERRORS = (UnreadableMessage, FactConflict, LateFact, WindowOverflow, PostingConflict)


def dead_letter_reason(error: Exception) -> str:
    """Why a message was set aside, as text that any store can hold."""
    cause = error.__cause__ if isinstance(error, UnreadableMessage) else None
    shown = cause or error
    # An error can quote half of a surrogate pair from the body, which has no UTF-8 form.
    return f"{type(shown).__name__}: {shown}".encode(errors="backslashreplace").decode()


def read_body[T](body: str, decode: Callable[[str], T]) -> T:
    """What the body holds, by a decoder of the codec. Raises UnreadableMessage if it cannot."""
    try:
        return decode(body)
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        # Only here: the same errors from a use case are bugs, and must not discard the message.
        raise UnreadableMessage("the body could not be decoded") from error
