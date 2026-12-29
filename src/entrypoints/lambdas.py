"""The functions that Lambda calls with messages from SQS, and the handlers behind them.

`split_files`, `record_events` and `post_parts` get their use cases from `lambda_wiring`. The
handlers take them as arguments and translate between a batch of messages and the use cases.
Every message is handled by itself: the response names those that failed, and Lambda deletes the
rest from the queue.
"""

import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TypedDict

from adapters.s3.files import created_names
from application.deliveries import Outcome
from application.use_cases.deliver_event import WAITS, DeliverEvent
from application.use_cases.deliver_part import DeliverPart
from application.use_cases.split_file import SplitFile
from entrypoints import lambda_wiring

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
    return handle_files(event, lambda_wiring.split_file())


def record_events(event: SqsEvent, context: object) -> BatchResponse:
    return handle_events(event, lambda_wiring.deliver_event())


def post_parts(event: SqsEvent, context: object) -> BatchResponse:
    return handle_parts(event, lambda_wiring.deliver_part())


def handle_files(event: SqsEvent, split_file: SplitFile) -> BatchResponse:
    """Split the files that each notification from S3 names."""

    def split_all(record: SqsRecord) -> Counter[str]:
        counts: Counter[str] = Counter()
        for name in created_names(record["body"]):
            report = split_file(name)
            counts.update(files=1, sent=report.sent, refused=report.refused)
        return counts

    return _handle_each(event, split_all, ("files", "sent", "refused"))


def handle_events(event: SqsEvent, deliver_event: DeliverEvent, workers: int = 4) -> BatchResponse:
    """Record facts, `workers` at a time, and send the parts of the windows that can close."""

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([deliver_event(record["body"], _count_of_waits(record))])

    return _handle_each(event, deliver, Outcome, workers)


def handle_parts(event: SqsEvent, deliver_part: DeliverPart) -> BatchResponse:
    """Post one part after the other."""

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
