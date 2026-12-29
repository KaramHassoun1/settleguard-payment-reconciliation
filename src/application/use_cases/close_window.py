"""Reconciles a window in one go, for a worker without a time limit."""

from application.freezing import check_frozen, freeze
from application.ports import ExceptionWriter, FactReader, JournalWriter, WindowState
from application.posting import post_matches
from domain.events import WindowClosed


class CloseWindow:
    def __init__(
        self,
        windows: WindowState,
        facts: FactReader,
        journal: JournalWriter,
        exceptions: ExceptionWriter,
        workers: int = 8,
    ) -> None:
        self._windows = windows
        self._facts = facts
        self._journal = journal
        self._exceptions = exceptions
        self._workers = workers

    def __call__(self, event: WindowClosed) -> bool:
        """Reconcile a window. False, with nothing posted, while facts are still missing.

        Every write is idempotent, so after a stop at any point it can be run again to finish.
        Raises WindowOverflow, with nothing posted, if there are more facts than expected, and
        FactConflict if the window is already closed with other expected counts.
        """
        if not freeze(self._windows, event):
            return False
        captures, rows = self._facts.load(event.window_id)
        check_frozen((len(captures), len(rows)), event)
        post_matches(self._journal, self._exceptions, captures, rows, self._workers)
        return True
