"""Freezes a window and hands it on in parts, for a worker with a time limit."""

from domain.models.events import WindowClosedEvent
from domain.models.message import OutgoingMessage
from domain.models.message_codec import part_to_json
from domain.models.window_part import FACTS_PER_PART, split_window
from domain.ports.message_sender_port import MessageSenderPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from domain.ports.window_state_port import WindowStatePort
from domain.services.shared.freezing import check_frozen, freeze_window


class WindowClosingInPartsService:
    def __init__(
        self,
        window_state_port: WindowStatePort,
        window_part_progress_port: WindowPartProgressPort,
        part_sender_port: MessageSenderPort,
        facts_per_part: int = FACTS_PER_PART,
    ) -> None:
        self._window_state_port = window_state_port
        self._window_part_progress_port = window_part_progress_port
        self._part_sender_port = part_sender_port
        self._facts_per_part = facts_per_part

    def close_window(self, event: WindowClosedEvent) -> bool:
        """Send a message for every part. False, with nothing sent, while facts are missing.

        Parts that are already posted are not sent, so after a stop at any point it can be run
        again. Raises the same errors as `WindowClosingService`, with nothing sent.
        """
        if not freeze_window(self._window_state_port, event):
            return False
        check_frozen(self._window_state_port.get_fact_counts(event.window_id), event)
        posted = self._window_part_progress_port.list_posted_parts(event.window_id)
        self._part_sender_port.send_messages(
            [
                OutgoingMessage(part_to_json(part))
                for part in split_window(event, self._facts_per_part)
                if part not in posted
            ]
        )
        return True
