"""Reconciles one part of a window that was closed in parts."""

from domain.models.window_part import WindowPart
from domain.ports.fact_reader_port import FactReaderPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from domain.ports.window_state_port import WindowStatePort
from domain.services.fact_posting_service import FactPostingService


class WindowPartPostingService:
    def __init__(
        self,
        window_state_port: WindowStatePort,
        fact_reader_port: FactReaderPort,
        window_part_progress_port: WindowPartProgressPort,
        fact_posting_service: FactPostingService,
    ) -> None:
        self._window_state_port = window_state_port
        self._fact_reader_port = fact_reader_port
        self._window_part_progress_port = window_part_progress_port
        self._fact_posting_service = fact_posting_service

    def post_part(self, part: WindowPart) -> None:
        """Reconcile one part of a closed window. Does nothing if the part is recorded as posted.

        Parts can be posted in any order, at the same time, and again after a stop at any point.
        Raises RuntimeError, with nothing posted, if the window is not closed.
        """
        if part in self._window_part_progress_port.list_posted_parts(part.window_id):
            return
        closed = self._window_state_port.find_window_closed_event(part.window_id)
        if closed is None:
            raise RuntimeError(
                f"window {part.window_id} is not closed, so its facts can still change"
            )
        captures, rows = self._fact_reader_port.list_facts_for_part(part)
        self._fact_posting_service.post_facts(captures, rows, closed.window_date)
        # Last, so that a part recorded as posted is complete.
        self._window_part_progress_port.mark_part_posted(part)
