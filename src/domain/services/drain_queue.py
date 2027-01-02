"""The loop of the local worker, around the rules for one message."""

from collections.abc import Callable
from dataclasses import dataclass

from domain.ports.queues import MessageQueue
from domain.services.handle_event import HandleEvent
from domain.services.shared.deliveries import PERMANENT_ERRORS, dead_letter_reason


@dataclass(frozen=True, slots=True)
class DrainReport:
    processed: int
    dead_lettered: int
    # Close events left on the queue, because facts they expect have not arrived.
    waiting: int


def _no_hook(point: str) -> None:
    pass


class DrainQueue:
    """`hook` is called with "before_ack" before each acknowledgement, so that tests can stop the
    process there.
    """

    def __init__(
        self,
        queue: MessageQueue,
        handle_event: HandleEvent,
        hook: Callable[[str], None] = _no_hook,
    ) -> None:
        self._queue = queue
        self._handle_event = handle_event
        self._hook = hook

    def __call__(self) -> DrainReport:
        """Process messages until the queue is empty or only incomplete close events are left.

        Stopping when a close event comes round again assumes first-in, first-out delivery: only
        then has everything behind it been tried. A queue that reorders messages needs another loop.

        After an error the message being handled is still in flight. The queue must be reopened
        before it is delivered again.
        """
        processed = dead_lettered = 0
        # The close events requeued since the last message that got anywhere.
        waiting: set[str] = set()
        while (message := self._queue.receive()) is not None:
            if message.id in waiting:
                # It came round again with nothing done in between, so nothing more can be.
                self._queue.requeue(message.id)
                break
            try:
                done = self._handle_event(message.body)
            except PERMANENT_ERRORS as error:
                self._queue.dead_letter(message.id, dead_letter_reason(error))
                dead_lettered += 1
                waiting.clear()
                continue
            if done:
                self._hook("before_ack")
                self._queue.ack(message.id)
                processed += 1
                waiting.clear()
            else:
                self._queue.requeue(message.id)
                waiting.add(message.id)
        return DrainReport(processed, dead_lettered, len(waiting))
