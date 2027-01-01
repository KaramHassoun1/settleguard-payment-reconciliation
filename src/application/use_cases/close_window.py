"""Reconciles a window in one go, for a worker without a time limit."""

from application.freezing import check_frozen, freeze
from application.ports import FactReader, WindowState
from application.use_cases.post_facts import PostFacts
from domain.events import WindowClosed


class CloseWindow:
    def __init__(self, windows: WindowState, facts: FactReader, post_facts: PostFacts) -> None:
        self._windows = windows
        self._facts = facts
        self._post_facts = post_facts

    def __call__(self, event: WindowClosed) -> bool:
        """Reconcile a window. False, with nothing posted, while facts are still missing.

        Every write is idempotent, so after a stop at any point it can be run again to finish.
        Raises WindowOverflow, with nothing posted, if there are more facts than expected, and
        FactConflict if the window is already closed with other expected counts or another date.
        """
        if not freeze(self._windows, event):
            return False
        captures, rows = self._facts.load(event.window_id)
        check_frozen((len(captures), len(rows)), event)
        self._post_facts(captures, rows, event.window_date)
        return True
