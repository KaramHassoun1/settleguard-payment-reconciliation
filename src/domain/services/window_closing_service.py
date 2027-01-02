"""Reconciles a window in one go, for a worker without a time limit."""

from domain.models.events import WindowClosedEvent
from domain.models.window_part import WindowPart
from domain.ports.fact_reader_port import FactReaderPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from domain.ports.window_state_port import WindowStatePort
from domain.services.fact_posting_service import FactPostingService
from domain.services.shared.freezing import check_frozen, freeze_window


class WindowClosingService:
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

    def close_window(self, event: WindowClosedEvent) -> bool:
        """Reconcile a window. False, with nothing posted, while facts are still missing.

        At the end the window is recorded as posted, as a single part. Every write is idempotent,
        so after a stop at any point it can be run again to finish. A window that is recorded
        already is posted again all the same.

        Raises WindowOverflowError, with nothing posted, if there are more facts than expected, and
        FactConflictError if the window is already closed with other expected counts or another
        date.
        """
        if not freeze_window(self._window_state_port, event):
            return False
        captures, rows = self._fact_reader_port.list_facts_for_window(event.window_id)
        check_frozen((len(captures), len(rows)), event)
        self._fact_posting_service.post_facts(captures, rows, event.window_date)
        # Last, so that a window recorded as posted is complete.
        self._window_part_progress_port.mark_part_posted(WindowPart(event.window_id, 0, 1))
        return True
