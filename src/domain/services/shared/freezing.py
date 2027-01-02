"""Closing a window so that its facts can no longer change, shared by the ways to close one."""

from domain.models.errors import FactConflictError, WindowOverflowError
from domain.models.events import WindowClosedEvent
from domain.ports.window_state_port import WindowStatePort


def freeze_window(window_state_port: WindowStatePort, event: WindowClosedEvent) -> bool:
    """Close the window. False, without closing it, while facts are missing.

    Raises WindowOverflowError, without closing it, if there are more facts than expected, and
    FactConflictError if it is already closed with other expected counts or another date.
    """
    counts = window_state_port.get_fact_counts(event.window_id)
    if counts != event.expected_counts:
        # First, because a closed window is frozen: waiting for more facts would never end.
        _reject_conflicting_close(window_state_port, event)
        _reject_overflow(counts, event)
        return False
    window_state_port.mark_window_closed(event)
    return True


def check_frozen(counts: tuple[int, int], event: WindowClosedEvent) -> None:
    """Check the counts of a frozen window, as a fact may have been accepted before the close."""
    _reject_overflow(counts, event)
    if counts != event.expected_counts:
        raise RuntimeError(
            f"window {event.window_id} lost facts: {counts} left of {event.expected_counts}"
        )


def _reject_conflicting_close(window_state_port: WindowStatePort, event: WindowClosedEvent) -> None:
    closed = window_state_port.find_window_closed_event(event.window_id)
    # Another worker may have closed it with the same counts and date since they were read.
    # That is fine.
    if closed is not None and not closed.agrees_with(event):
        raise FactConflictError(
            f"window {event.window_id} is already closed with other counts or another date"
        )


def _reject_overflow(counts: tuple[int, int], event: WindowClosedEvent) -> None:
    captures, rows = counts
    if captures > event.expected_captures or rows > event.expected_rows:
        raise WindowOverflowError(
            f"window {event.window_id} holds {counts} captures and rows, "
            f"but expects {event.expected_counts}"
        )
