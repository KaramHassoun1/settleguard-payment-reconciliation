"""Reconciles a window in one go, for a worker without a time limit."""

from domain.models.events import WindowClosed
from domain.models.parts import Part
from domain.ports.facts import FactReader, PartProgress, WindowState
from domain.services.post_facts import PostFacts
from domain.services.shared.freezing import check_frozen, freeze


class CloseWindow:
    def __init__(
        self,
        windows: WindowState,
        facts: FactReader,
        progress: PartProgress,
        post_facts: PostFacts,
    ) -> None:
        self._windows = windows
        self._facts = facts
        self._progress = progress
        self._post_facts = post_facts

    def __call__(self, event: WindowClosed) -> bool:
        """Reconcile a window. False, with nothing posted, while facts are still missing.

        At the end the window is recorded as posted, as a single part. Every write is idempotent,
        so after a stop at any point it can be run again to finish. A window that is recorded
        already is posted again all the same.

        Raises WindowOverflow, with nothing posted, if there are more facts than expected, and
        FactConflict if the window is already closed with other expected counts or another date.
        """
        if not freeze(self._windows, event):
            return False
        captures, rows = self._facts.load(event.window_id)
        check_frozen((len(captures), len(rows)), event)
        self._post_facts(captures, rows, event.window_date)
        # Last, so that a window recorded as posted is complete.
        self._progress.mark_posted(Part(event.window_id, 0, 1))
        return True
