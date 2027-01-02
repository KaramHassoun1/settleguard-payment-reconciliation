"""What the functions share: the types of a batch of messages, and how one is handled.

Every message is handled by itself: the response names those that failed, and Lambda deletes the
rest from the queue.
"""

import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TypedDict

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


def handle_messages(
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
