"""The three functions with their queues and files in one process, driven by a seed."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from io import BytesIO
from threading import Lock
from typing import NamedTuple, cast
from urllib.parse import quote_plus

from adapters.sqs.message_sqs_adapter import MessageSendError
from domain.models.message import OutgoingMessage
from domain.models.window_part import FACTS_PER_PART
from domain.ports.calendar_port import CalendarPort
from domain.ports.file_reader_port import FileReaderPort
from domain.ports.message_sender_port import MessageSenderPort
from domain.services.file_splitting_service import FileSplittingService
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord
from entrypoints.lambdas.post_parts.post_parts import handle_parts
from entrypoints.lambdas.record_events.record_events import handle_events
from entrypoints.lambdas.split_files.split_files import handle_files
from tests.assembly import (
    AnyFactStore,
    AnyLedger,
    build_event_delivery_service,
    build_window_part_delivery_service,
)
from tests.fakes import CalendarInMemoryAdapter

MAX_RECEIVES = 5

_MAX_MESSAGE_BYTES = 1_048_576
_MAX_ATTRIBUTES = 10
_MAX_DELAY_SECONDS = 900
_RETENTION_SECONDS = 4 * 24 * 60 * 60
# Written out from the AWS documentation, not taken from the code that this puts to the test.
_ALLOWED = re.compile(r"[\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]+")


def notification(*names: str) -> str:
    """What S3 puts on a queue for new files, with the names encoded as S3 does."""
    return json.dumps(
        {
            "Records": [
                {
                    "eventName": "ObjectCreated:Put",
                    "s3": {
                        "bucket": {"name": "inbox-bucket"},
                        "object": {"key": quote_plus(name, safe="/")},
                    },
                }
                for name in names
            ]
        }
    )


# What S3 sends once, when notifications are set up.
S3_TEST_MESSAGE = json.dumps(
    {"Service": "Amazon S3", "Event": "s3:TestEvent", "Bucket": "inbox-bucket"}
)


def sqs_record(
    message_id: str, body: str, attributes: Mapping[str, str] | None = None, receives: int = 1
) -> SqsRecord:
    """A message as Lambda passes it to a function, with only some of the fields nobody reads."""
    record: object = {
        "messageId": message_id,
        "body": body,
        "attributes": {"ApproximateReceiveCount": str(receives)},
        "messageAttributes": {
            name: {"dataType": "String", "stringValue": value}
            for name, value in (attributes or {}).items()
        },
        "eventSource": "aws:sqs",
    }
    return cast(SqsRecord, record)


@dataclass
class Clock:
    """Virtual time in seconds."""

    now: int = 0


class Refused(Exception):
    """SQS does not take this message."""


@dataclass(slots=True)
class QueuedMessage:
    id: str
    body: str
    attributes: Mapping[str, str]
    visible_at: int
    receives: int = 0
    # Whether it came back although it had been handled.
    repeated: bool = False


class StandardQueue(MessageSenderPort):
    """A standard SQS queue in memory.

    Messages arrive in random order. A share of them, `repeats`, arrives again after it was
    handled. A message that was received MAX_RECEIVES times and is still there moves to the
    dead-letter queue. What SQS refuses is refused here, while `moto` would accept it. This
    follows the AWS documentation and was not checked on AWS.

    It is kinder than SQS where
    - a send that SQS would accept never fails, unless `failing_sends` names it,
    - a send that fails has delivered the first of its messages or none, never any other subset, and
      never all of them with only the answer lost,
    - a batch is settled before the next one is received, so no message is with two functions at
      once,
    - a message is repeated only once, and never within the batch that holds it,
    - a failed message is back at once and not after the visibility timeout, unless
      `hides_failed_for` says how long that is,
    - time moves only when nothing can be received, so a delayed message comes after all others,
    - the names of attributes are not checked.
    """

    def __init__(
        self,
        name: str,
        clock: Clock,
        rng: random.Random,
        dead_letters: StandardQueue | None = None,
        repeats: float = 0.0,
    ) -> None:
        self._name = name
        self._clock = clock
        self._rng = rng
        self._dead_letters = dead_letters
        self._repeats = repeats
        self._messages: dict[str, QueuedMessage] = {}
        # A handler sends from several threads.
        self._lock = Lock()
        # How many messages were ever sent to it.
        self.sent = 0
        # The sends that fail for a passing reason, numbered from 1. A send of nothing has no
        # number, as MessageSqsAdapter makes no request for it.
        self.failing_sends: Collection[int] = ()
        self._sends = 0
        # How many of them have failed so far.
        self.failed_sends = 0
        # The visibility timeout of a failed message, in seconds.
        self.hides_failed_for = 0

    def __len__(self) -> int:
        """How many messages it holds, delayed ones included."""
        return len(self._messages)

    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        """Raises Refused at the first message that SQS does not take. Those before it are sent.

        Raises MessageSendError for a send that is to fail, after some of its messages were sent, or
        none, but never all.
        """
        outgoing = list(messages)
        if not outgoing:
            return
        with self._lock:
            self._sends += 1
            fails = self._sends in self.failing_sends
            accepted = self._rng.randrange(len(outgoing)) if fails else len(outgoing)
            for message in outgoing[:accepted]:
                _refuse_if_invalid(message)
                self._accept(message)
            if fails:
                self.failed_sends += 1
                raise MessageSendError(f"{len(outgoing) - accepted} messages were not sent")

    def next_visible_at(self) -> int:
        """When the first of its messages can be received, which may be in the past."""
        return min(message.visible_at for message in self._messages.values())

    def receive(self, limit: int) -> list[QueuedMessage]:
        """Up to `limit` messages, which the queue holds again only if `settle` returns them."""
        visible = [m for m in self._messages.values() if m.visible_at <= self._clock.now]
        batch = self._rng.sample(visible, min(limit, len(visible)))
        for message in batch:
            del self._messages[message.id]
            message.receives += 1
        return batch

    def settle(self, batch: Iterable[QueuedMessage], failed: Collection[str]) -> None:
        """Delete the messages of a batch, except those that failed and those to be repeated."""
        for message in batch:
            if message.id not in failed:
                if message.repeated or self._rng.random() >= self._repeats:
                    continue
                message.repeated = True
            else:
                message.visible_at = self._clock.now + self.hides_failed_for
            if message.receives >= MAX_RECEIVES and self._dead_letters is not None:
                # SQS moves it by itself, so this is not a send that could fail.
                self._dead_letters._accept(_outgoing(message))
            else:
                self._messages[message.id] = message

    def messages(self) -> list[OutgoingMessage]:
        """What it holds, without receiving it."""
        return [_outgoing(message) for message in self._messages.values()]

    def move_to(self, queue: StandardQueue) -> None:
        """Send every message to another queue, as is done with dead letters after a repair."""
        queue.send_messages(self.messages())
        self._messages.clear()

    def _accept(self, message: OutgoingMessage) -> None:
        self.sent += 1
        id = f"{self._name}-{self.sent}"
        visible_at = self._clock.now + message.delay_seconds
        self._messages[id] = QueuedMessage(id, message.body, dict(message.attributes), visible_at)


def _outgoing(message: QueuedMessage) -> OutgoingMessage:
    return OutgoingMessage(message.body, attributes=message.attributes)


def _refuse_if_invalid(message: OutgoingMessage) -> None:
    # Stricter than the port on purpose: MessageSqsAdapter shortens a longer delay without a word,
    # so only this refusal shows that a wait of our own has grown beyond what SQS allows.
    if not 0 <= message.delay_seconds <= _MAX_DELAY_SECONDS:
        raise Refused(f"a delay of {message.delay_seconds} seconds")
    if len(message.attributes) > _MAX_ATTRIBUTES:
        raise Refused(f"{len(message.attributes)} attributes")
    if not all([message.body, *message.attributes.values()]):
        raise Refused("an empty body or attribute")
    # First, because text with half of a surrogate pair has no size in bytes.
    if not all(map(_ALLOWED.fullmatch, [message.body, *message.attributes.values()])):
        raise Refused("a character outside the allowed set")
    size = len(message.body.encode()) + sum(
        len(f"{name}String{value}".encode()) for name, value in message.attributes.items()
    )
    if size > _MAX_MESSAGE_BYTES:
        raise Refused(f"{size} bytes")


class FileInMemoryAdapter(FileReaderPort):
    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def put(self, name: str, content: bytes) -> None:
        self._files[name] = content

    def list_file_lines(self, name: str) -> Iterator[bytes]:
        for line in BytesIO(self._files[name]):
            yield line.removesuffix(b"\n")


class _Function(NamedTuple):
    """A handler and the queue that feeds it."""

    queue: StandardQueue
    batch_size: int
    handle: Callable[[SqsEvent], BatchResponse]


class Pipeline:
    """Runs files through the real handlers, with a StandardQueue wherever AWS has SQS.

    With one worker, a seed always gives the same run. With more, the order in which threads finish
    also counts, so the same seed can give another run.
    One function runs at a time. Writers that compete are the subject of the contention tests.
    It is kinder than Lambda in that a function has no time limit and no memory limit, and is never
    killed. The crash tests kill one.
    """

    def __init__(
        self,
        facts: AnyFactStore,
        ledger: AnyLedger,
        seed: int,
        *,
        facts_per_part: int = FACTS_PER_PART,
        workers: int = 1,
        repeats: float = 0.1,
        calendar: CalendarPort | None = None,
    ) -> None:
        self._rng = random.Random(seed)
        self.clock = Clock()

        def queue(name: str, dead_letters: StandardQueue | None = None) -> StandardQueue:
            return StandardQueue(name, self.clock, self._rng, dead_letters, repeats)

        self.files_dead_letters = queue("files-dead-letters")
        self.events_dead_letters = queue("events-dead-letters")
        self.parts_dead_letters = queue("parts-dead-letters")
        self.files = queue("files", self.files_dead_letters)
        self.events = queue("events", self.events_dead_letters)
        self.parts = queue("parts", self.parts_dead_letters)
        self._inbox = FileInMemoryAdapter()
        file_splitting_service = FileSplittingService(
            self._inbox, self.events, self.events_dead_letters
        )
        # One for both, as the table of the functions is.
        calendar = calendar or CalendarInMemoryAdapter()
        event_delivery_service = build_event_delivery_service(
            facts, self.events, self.parts, self.events_dead_letters, facts_per_part, calendar
        )
        window_part_delivery_service = build_window_part_delivery_service(
            facts, ledger, self.parts_dead_letters, workers, calendar
        )
        self._functions = [
            _Function(self.files, 1, lambda event: handle_files(event, file_splitting_service)),
            _Function(
                self.events, 10, lambda event: handle_events(event, event_delivery_service, workers)
            ),
            _Function(
                self.parts, 1, lambda event: handle_parts(event, window_part_delivery_service)
            ),
        ]
        self.files.send_messages([OutgoingMessage(S3_TEST_MESSAGE)])

    def upload(self, name: str, content: bytes) -> None:
        """Put a file in the inbox, which sends its notification."""
        self._inbox.put(name, content)
        self.files.send_messages([OutgoingMessage(notification(name))])

    def run(self, until: int | None = None) -> None:
        """Deliver messages until the three queues are empty. Dead letters stay where they are.

        With `until`, a time of the clock, messages delayed beyond it are left in their queues.
        Raises if the run takes longer than SQS keeps a message by default, as a message that
        comes back for ever would.
        """
        while waiting := [function for function in self._functions if len(function.queue)]:
            # Moves on only if nothing can be received now.
            earliest = min(function.queue.next_visible_at() for function in waiting)
            if until is not None and earliest > until:
                return
            self.clock.now = max(self.clock.now, earliest)
            if self.clock.now > _RETENTION_SECONDS:
                raise RuntimeError("messages are left after 4 days")
            self._call(
                self._rng.choice(
                    [f for f in waiting if f.queue.next_visible_at() <= self.clock.now]
                )
            )

    def dead_letters(self) -> list[OutgoingMessage]:
        """Everything that was set aside, from all three queues."""
        queues = (self.files_dead_letters, self.events_dead_letters, self.parts_dead_letters)
        return [message for queue in queues for message in queue.messages()]

    def _call(self, function: _Function) -> None:
        batch = function.queue.receive(self._rng.randint(1, function.batch_size))
        records = [sqs_record(m.id, m.body, m.attributes, m.receives) for m in batch]
        # Lambda passes JSON both ways. An error that leaves the handler ends the run.
        event: SqsEvent = json.loads(json.dumps({"Records": records}))
        response: BatchResponse = json.loads(json.dumps(function.handle(event)))
        failed = {failure["itemIdentifier"] for failure in response["batchItemFailures"]}
        # Lambda returns the whole batch if the response names a message that is not in it.
        assert failed <= {message.id for message in batch}
        function.queue.settle(batch, failed)
