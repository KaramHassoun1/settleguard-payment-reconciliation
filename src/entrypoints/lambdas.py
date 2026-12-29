"""The functions that Lambda calls with messages from SQS, and the handlers behind them.

`split_files`, `record_events` and `post_parts` build their ports from the environment. The
handlers take them as arguments and translate between a batch of messages and the use cases.
Every message is handled by itself: the response names those that failed, and Lambda deletes the
rest from the queue.
"""

import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import TypedDict

from adapters import aws
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from adapters.s3.files import S3Files, created_names
from adapters.sqs.sender import SqsSender
from application.deliveries import Outcome
from application.parts import FACTS_PER_PART
from application.ports import FactStore, FileStore, Ledger, MessageSender
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.deliver_event import WAITS, DeliverEvent
from application.use_cases.deliver_part import DeliverPart
from application.use_cases.handle_event import HandleEvent
from application.use_cases.post_part import PostPart
from application.use_cases.record_fact import RecordFact
from application.use_cases.split_file import SplitFile

# The environment variables that name what the functions work on.
INBOX_BUCKET = "INBOX_BUCKET"
TABLE_NAME = "TABLE_NAME"
EVENTS_QUEUE_URL = "EVENTS_QUEUE_URL"
EVENTS_DEAD_LETTERS_URL = "EVENTS_DEAD_LETTERS_URL"
PARTS_QUEUE_URL = "PARTS_QUEUE_URL"
PARTS_DEAD_LETTERS_URL = "PARTS_DEAD_LETTERS_URL"

# Threads that send the lines of a file.
_SENDERS = 8

_LOG = logging.getLogger(__name__)
# Lambda's root logger starts at WARNING, which would hide the counts of each call.
_LOG.setLevel(logging.INFO)


class SqsAttribute(TypedDict):
    stringValue: str


class SqsRecord(TypedDict):
    """The fields of a message that the handlers read. Lambda passes more."""

    messageId: str
    body: str
    messageAttributes: Mapping[str, SqsAttribute]


class SqsEvent(TypedDict):
    Records: list[SqsRecord]


class BatchItemFailure(TypedDict):
    itemIdentifier: str


class BatchResponse(TypedDict):
    batchItemFailures: list[BatchItemFailure]


def split_files(event: SqsEvent, context: object) -> BatchResponse:
    return handle_files(event, *_ports_for_files())


def record_events(event: SqsEvent, context: object) -> BatchResponse:
    return handle_events(event, *_ports_for_events())


def post_parts(event: SqsEvent, context: object) -> BatchResponse:
    return handle_parts(event, *_ports_for_parts())


def handle_files(
    event: SqsEvent, files: FileStore, events: MessageSender, dead_letters: MessageSender
) -> BatchResponse:
    """Split the files that each notification from S3 names."""
    split_file = SplitFile(files, events, dead_letters)

    def split_all(record: SqsRecord) -> Counter[str]:
        counts: Counter[str] = Counter()
        for name in created_names(record["body"]):
            report = split_file(name)
            counts.update(files=1, sent=report.sent, refused=report.refused)
        return counts

    return _handle_each(event, split_all, ("files", "sent", "refused"))


def handle_events(
    event: SqsEvent,
    facts: FactStore,
    events: MessageSender,
    parts: MessageSender,
    dead_letters: MessageSender,
    workers: int = 4,
    facts_per_part: int = FACTS_PER_PART,
) -> BatchResponse:
    """Record facts, `workers` at a time, and send the parts of the windows that can close."""
    close = CloseInParts(facts, facts, parts, facts_per_part)
    deliver_event = DeliverEvent(HandleEvent(RecordFact(facts), close), events, dead_letters)

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([deliver_event(record["body"], _count_of_waits(record))])

    return _handle_each(event, deliver, Outcome, workers)


def handle_parts(
    event: SqsEvent,
    facts: FactStore,
    ledger: Ledger,
    dead_letters: MessageSender,
    workers: int = 8,
) -> BatchResponse:
    """Post one part after the other, each with `workers` threads."""
    post_part = PostPart(facts, facts, facts, ledger, ledger, workers)
    deliver_part = DeliverPart(post_part, dead_letters)

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([deliver_part(record["body"])])

    return _handle_each(event, deliver, Outcome)


def _handle_each(
    event: SqsEvent,
    handle: Callable[[SqsRecord], Counter[str]],
    outcomes: Iterable[str],
    workers: int = 1,
) -> BatchResponse:
    """Handle every message by itself, and log one line with the sum of what `handle` counted."""

    def attempt(record: SqsRecord) -> Counter[str] | None:
        try:
            return handle(record)
        except Exception:  # noqa: BLE001 - whatever it is, only this message has to come back
            _LOG.exception("message %s failed", record["messageId"])
            return None

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(attempt, event["Records"]))
    failures: list[BatchItemFailure] = [
        {"itemIdentifier": record["messageId"]}
        for record, counts in zip(event["Records"], results, strict=True)
        if counts is None
    ]
    # Every outcome is in the line, also those that did not occur.
    totals = Counter(dict.fromkeys(outcomes, 0))
    for counts in results:
        totals.update(counts or {})
    _LOG.info(json.dumps({**totals, "failed": len(failures)}))
    return {"batchItemFailures": failures}


def _count_of_waits(record: SqsRecord) -> int:
    """How often a close event has waited. SQS counts receives, which are for errors."""
    waits = record["messageAttributes"].get(WAITS)
    return 0 if waits is None else int(waits["stringValue"])


# Built at the first call and kept for the life of the process. A function calls only one of these.


@cache
def _ports_for_files() -> tuple[FileStore, MessageSender, MessageSender]:
    sqs = aws.sqs_client()
    return (
        S3Files(aws.s3_client(), _setting(INBOX_BUCKET)),
        SqsSender(sqs, _setting(EVENTS_QUEUE_URL), workers=_SENDERS),
        SqsSender(sqs, _setting(EVENTS_DEAD_LETTERS_URL), workers=_SENDERS),
    )


@cache
def _ports_for_events() -> tuple[FactStore, MessageSender, MessageSender, MessageSender]:
    sqs = aws.sqs_client()
    return (
        DynamoFactStore(aws.dynamodb_client(), _setting(TABLE_NAME)),
        SqsSender(sqs, _setting(EVENTS_QUEUE_URL)),
        SqsSender(sqs, _setting(PARTS_QUEUE_URL)),
        SqsSender(sqs, _setting(EVENTS_DEAD_LETTERS_URL)),
    )


@cache
def _ports_for_parts() -> tuple[FactStore, Ledger, MessageSender]:
    dynamodb, table = aws.dynamodb_client(), _setting(TABLE_NAME)
    return (
        DynamoFactStore(dynamodb, table),
        DynamoLedger(dynamodb, table),
        SqsSender(aws.sqs_client(), _setting(PARTS_DEAD_LETTERS_URL)),
    )


def _setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"the environment variable {name} is not set")
    return value
