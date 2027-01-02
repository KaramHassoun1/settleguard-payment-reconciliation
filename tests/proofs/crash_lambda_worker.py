"""A worker that runs the real handlers and kills itself on the nth call of one hook.

    python -m tests.proofs.crash_lambda_worker <queues> <table> <crash_point> <nth>

`queues` is the directory of three SqliteQueue files, which stand in for the SQS queues. The events
are taken in the order of their queue, each followed by the parts and sections that wait.

The crash point is one that DynamoLedger names ("before_post", "after_post", "before_change",
"after_change", "before_exception"), "before_mark" (the part is posted but not yet recorded),
"after_send" (the message of a part or a section is in its queue), "after_advance" (the calendar
holds the day, but no section is sent), or "none" to run to the end. A run that ends prints how
often it passed each point.
"""

import json
import os
import signal
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import date
from pathlib import Path

from domain.models.messages import OutgoingMessage
from domain.models.parts import Part
from domain.ports.queues import MessageSender
from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from external.dynamodb.client.local import make_client
from external.sqlite.adapters.queue import SqliteQueue
from handlers.lambdas.batch import BatchResponse, SqsEvent
from handlers.lambdas.post_parts.handler import handle_parts
from handlers.lambdas.record_events.handler import handle_events
from tests.assembly import deliver_event, deliver_part
from tests.simulated_aws import sqs_record

EVENTS = "events.db"
PARTS = "parts.db"
DEAD_LETTERS = "dead-letters.db"
# Small, so that a window of a few dozen facts has several parts.
FACTS_PER_PART = 20


class QueueSender(MessageSender):
    """Sends to a SqliteQueue file, one send per message.

    The file is opened for each send, because the handlers send from a thread of their own and a
    SQLite connection stays with its thread. Opening releases what is in flight, so the file must
    not be one whose message is being handled. Only the body is kept: every window of the proofs is
    complete, so no close event waits and is sent again.
    """

    def __init__(self, path: Path, sent: Callable[[], None] = lambda: None) -> None:
        self._path = path
        self._sent = sent

    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        for message in messages:
            with closing(SqliteQueue(self._path)) as queue:
                queue.send([message.body])
            self._sent()


class HookedFactStore(DynamoFactStore):
    """Calls `before_mark` before it records a part as posted."""

    def __init__(self, table: str, before_mark: Callable[[], None]) -> None:
        super().__init__(make_client(), table)
        self._before_mark = before_mark

    def mark_posted(self, part: Part) -> None:
        self._before_mark()
        super().mark_posted(part)


class HookedCalendar(DynamoCalendar):
    """Calls `after_advance` once it holds the day."""

    def __init__(self, table: str, after_advance: Callable[[], None]) -> None:
        super().__init__(make_client(), table)
        self._after_advance = after_advance

    def advance(self, day: date) -> None:
        super().advance(day)
        self._after_advance()


def consume_one(queue: SqliteQueue, handle: Callable[[SqsEvent], BatchResponse]) -> bool:
    """Pass the next message to the handler, and delete it unless the handler reports it.

    A reported message stays in flight, and the worker stops, as nothing here should fail.
    Returns False if there is no message.
    """
    message = queue.receive()
    if message is None:
        return False
    record = sqs_record(message.id, message.body, receives=message.receives)
    if handle({"Records": [record]})["batchItemFailures"]:
        sys.exit(f"the handler reported message {message.id}")
    queue.ack(message.id)
    return True


def main(queues: Path, table: str, crash_point: str, nth: int) -> None:
    calls: Counter[str] = Counter()

    def reach(point: str) -> None:
        calls[point] += 1
        if point == crash_point and calls[point] == nth:
            # SIGKILL cannot be caught, so no cleanup of any kind runs.
            os.kill(os.getpid(), signal.SIGKILL)

    facts = HookedFactStore(table, lambda: reach("before_mark"))
    ledger = DynamoLedger(make_client(), table, reach)
    calendar = HookedCalendar(table, lambda: reach("after_advance"))
    with (
        closing(SqliteQueue(queues / EVENTS)) as events,
        closing(SqliteQueue(queues / PARTS)) as parts,
    ):
        # A close event would be sent to its own queue only to wait, which none here does.
        to_events = QueueSender(queues / EVENTS)
        to_parts = QueueSender(queues / PARTS, lambda: reach("after_send"))
        set_aside = QueueSender(queues / DEAD_LETTERS)
        # One thread, so that the nth call is the same one on every run.
        record = deliver_event(facts, to_events, to_parts, set_aside, FACTS_PER_PART, calendar)
        post = deliver_part(facts, ledger, set_aside, workers=1, calendar=calendar)
        # The parts queue is emptied after every event, so that a window is posted before the next
        # day starts. Also when there is no event left, for what a killed worker left behind.
        event_handled = True
        while event_handled:
            event_handled = consume_one(events, lambda e: handle_events(e, record, workers=1))
            while consume_one(parts, lambda e: handle_parts(e, post)):
                pass
    print(json.dumps(calls))


if __name__ == "__main__":
    queues, table, crash_point, nth = sys.argv[1:]
    main(Path(queues), table, crash_point, int(nth))
