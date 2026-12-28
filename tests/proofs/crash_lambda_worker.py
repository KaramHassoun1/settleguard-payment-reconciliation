"""A worker that runs the real handlers and kills itself on the nth call of one hook.

    python -m tests.proofs.crash_lambda_worker <queues> <table> <crash_point> <nth>

`queues` is the directory of three SqliteQueue files, which stand in for the SQS queues. The crash
point is "before_post", "after_post", "before_mark" (the part is posted but not yet recorded),
"after_send" (a part message is in its queue), or "none" to run to the end. A run that ends prints
how often it passed each point.
"""

import json
import os
import signal
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path

from settleguard.adapters.dynamodb.client import make_client
from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.adapters.sqlite.queue import SqliteQueue
from settleguard.application.parts import Part
from settleguard.application.ports import OutgoingMessage
from settleguard.entrypoints.lambdas import BatchResponse, SqsEvent, handle_events, handle_parts
from tests.simulated_aws import sqs_record

EVENTS = "events.db"
PARTS = "parts.db"
DEAD_LETTERS = "dead-letters.db"
# Small, so that a window of a few dozen facts has several parts.
FACTS_PER_PART = 20


class QueueSender:
    """Implements the MessageSender port on a SqliteQueue file, one send per message.

    The file is opened for each send, because the handlers send from a thread of their own and a
    SQLite connection stays with its thread. Opening releases what is in flight, so the file must
    not be one whose message is being handled. Only the body is kept: the window of the proof is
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


def consume(queue: SqliteQueue, handle: Callable[[SqsEvent], BatchResponse]) -> None:
    """Pass each message to the handler, and delete it unless the handler reports it.

    A reported message stays in flight, and the worker stops, as nothing here should fail.
    """
    while message := queue.receive():
        record = sqs_record(message.id, message.body, receives=message.receives)
        if handle({"Records": [record]})["batchItemFailures"]:
            sys.exit(f"the handler reported message {message.id}")
        queue.ack(message.id)


def main(queues: Path, table: str, crash_point: str, nth: int) -> None:
    calls: Counter[str] = Counter()

    def reach(point: str) -> None:
        calls[point] += 1
        if point == crash_point and calls[point] == nth:
            # SIGKILL cannot be caught, so no cleanup of any kind runs.
            os.kill(os.getpid(), signal.SIGKILL)

    facts = HookedFactStore(table, lambda: reach("before_mark"))
    ledger = DynamoLedger(make_client(), table, reach)
    with (
        closing(SqliteQueue(queues / EVENTS)) as events,
        closing(SqliteQueue(queues / PARTS)) as parts,
    ):
        # A close event would be sent to its own queue only to wait, which none here does.
        to_events = QueueSender(queues / EVENTS)
        to_parts = QueueSender(queues / PARTS, lambda: reach("after_send"))
        set_aside = QueueSender(queues / DEAD_LETTERS)
        # One thread, so that the nth call is the same one on every run.
        consume(
            events,
            lambda event: handle_events(
                event, facts, to_events, to_parts, set_aside, 1, FACTS_PER_PART
            ),
        )
        consume(parts, lambda event: handle_parts(event, facts, ledger, set_aside, workers=1))
    print(json.dumps(calls))


if __name__ == "__main__":
    queues, table, crash_point, nth = sys.argv[1:]
    main(Path(queues), table, crash_point, int(nth))
