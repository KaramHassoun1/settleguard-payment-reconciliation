"""Reconciles one part of a window that was closed in parts."""

from application.parts import Part
from application.ports import FactReader, PartProgress, WindowState
from application.use_cases.post_facts import PostFacts


class PostPart:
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

    def __call__(self, part: Part) -> None:
        """Reconcile one part of a closed window. Does nothing if the part is recorded as posted.

        Parts can be posted in any order, at the same time, and again after a stop at any point.
        Raises RuntimeError, with nothing posted, if the window is not closed.
        """
        if part in self._progress.posted_parts(part.window_id):
            return
        closed = self._windows.closed_window(part.window_id)
        if closed is None:
            raise RuntimeError(
                f"window {part.window_id} is not closed, so its facts can still change"
            )
        captures, rows = self._facts.load_part(part)
        self._post_facts(captures, rows, closed.window_date)
        # Last, so that a part recorded as posted is complete.
        self._progress.mark_posted(part)
