"""Reconciles one part of a window that was closed in parts."""

from application.parts import Part
from application.ports import (
    ExceptionWriter,
    FactReader,
    JournalWriter,
    PartProgress,
    WindowState,
)
from application.posting import post_matches


class PostPart:
    def __init__(
        self,
        windows: WindowState,
        facts: FactReader,
        progress: PartProgress,
        journal: JournalWriter,
        exceptions: ExceptionWriter,
        workers: int = 8,
    ) -> None:
        self._windows = windows
        self._facts = facts
        self._progress = progress
        self._journal = journal
        self._exceptions = exceptions
        self._workers = workers

    def __call__(self, part: Part) -> None:
        """Reconcile one part of a closed window. Does nothing if the part is recorded as posted.

        Parts can be posted in any order, at the same time, and again after a stop at any point.
        Raises RuntimeError, with nothing posted, if the window is not closed.
        """
        if part in self._progress.posted_parts(part.window_id):
            return
        if self._windows.closed_window(part.window_id) is None:
            raise RuntimeError(
                f"window {part.window_id} is not closed, so its facts can still change"
            )
        captures, rows = self._facts.load_part(part)
        post_matches(self._journal, self._exceptions, captures, rows, self._workers)
        # Last, so that a part recorded as posted is complete.
        self._progress.mark_posted(part)
