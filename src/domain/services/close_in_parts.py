"""Freezes a window and hands it on in parts, for a worker with a time limit."""

from domain.models.codec import part_to_json
from domain.models.events import WindowClosed
from domain.models.messages import OutgoingMessage
from domain.models.parts import FACTS_PER_PART, split
from domain.ports.facts import PartProgress, WindowState
from domain.ports.queues import MessageSender
from domain.services.shared.freezing import check_frozen, freeze


class CloseInParts:
    def __init__(
        self,
        windows: WindowState,
        progress: PartProgress,
        parts: MessageSender,
        facts_per_part: int = FACTS_PER_PART,
    ) -> None:
        self._windows = windows
        self._progress = progress
        self._parts = parts
        self._facts_per_part = facts_per_part

    def __call__(self, event: WindowClosed) -> bool:
        """Send a message for every part. False, with nothing sent, while facts are missing.

        Parts that are already posted are not sent, so after a stop at any point it can be run
        again. Raises the same errors as `CloseWindow`, with nothing sent.
        """
        if not freeze(self._windows, event):
            return False
        check_frozen(self._windows.counts(event.window_id), event)
        posted = self._progress.posted_parts(event.window_id)
        self._parts.send(
            [
                OutgoingMessage(part_to_json(part))
                for part in split(event, self._facts_per_part)
                if part not in posted
            ]
        )
        return True
