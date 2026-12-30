"""The function that Lambda calls with the messages of the events queue."""

from collections import Counter

from application.deliveries import Outcome
from application.use_cases.deliver_event import WAITS, DeliverEvent
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_each
from entrypoints.lambdas.record_events import wiring


def record_events(event: SqsEvent, context: object) -> BatchResponse:
    return handle_events(event, wiring.deliver_event())


def handle_events(event: SqsEvent, deliver_event: DeliverEvent, workers: int = 4) -> BatchResponse:
    """Record facts, `workers` at a time, and send the parts of the windows that can close."""

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([deliver_event(record["body"], _count_of_waits(record))])

    return handle_each(event, deliver, Outcome, workers)


def _count_of_waits(record: SqsRecord) -> int:
    """How often a close event has waited. SQS counts receives, which are for errors."""
    waits = record["messageAttributes"].get(WAITS)
    return 0 if waits is None else int(waits["stringValue"])
