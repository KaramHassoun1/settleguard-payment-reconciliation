"""The loop of the local worker, around the rules for one message."""

from collections.abc import Callable
from dataclasses import dataclass

from domain.ports.message_queue_port import MessageQueuePort
from domain.services.event_handling_service import EventHandlingService
from domain.services.shared.deliveries import PERMANENT_ERRORS, describe_dead_letter


@dataclass(frozen=True, slots=True)
class QueueDrainReport:
    processed: int
    dead_lettered: int
    # Close events left on the queue, because facts they expect have not arrived.
    waiting: int


def _no_hook(point: str) -> None:
    pass


class QueueDrainingService:
    """`hook` is called with "before_ack" before each acknowledgement, so that tests can stop the
    process there.
    """

    def __init__(
        self,
        message_queue_port: MessageQueuePort,
        event_handling_service: EventHandlingService,
        hook: Callable[[str], None] = _no_hook,
    ) -> None:
        self._message_queue_port = message_queue_port
        self._event_handling_service = event_handling_service
        self._hook = hook

    def drain_queue(self) -> QueueDrainReport:
        """Process messages until the queue is empty or only incomplete close events are left.

        Stopping when a close event comes round again assumes first-in, first-out delivery: only
        then has everything behind it been tried. A queue that reorders messages needs another loop.

        After an error the message being handled is still in flight. The queue must be reopened
        before it is delivered again.
        """
        processed = dead_lettered = 0
        # The close events requeued since the last message that got anywhere.
        waiting: set[str] = set()
        while (message := self._message_queue_port.receive_message()) is not None:
            if message.id in waiting:
                # It came round again with nothing done in between, so nothing more can be.
                self._message_queue_port.requeue_message(message.id)
                break
            try:
                done = self._event_handling_service.handle_event(message.body)
            except PERMANENT_ERRORS as error:
                self._message_queue_port.set_message_aside(message.id, describe_dead_letter(error))
                dead_lettered += 1
                waiting.clear()
                continue
            if done:
                self._hook("before_ack")
                self._message_queue_port.acknowledge_message(message.id)
                processed += 1
                waiting.clear()
            else:
                self._message_queue_port.requeue_message(message.id)
                waiting.add(message.id)
        return QueueDrainReport(processed, dead_lettered, len(waiting))
