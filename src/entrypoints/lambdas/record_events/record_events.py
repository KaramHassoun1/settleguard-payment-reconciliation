"""The function that Lambda calls with the messages of the events queue."""

from collections import Counter

from domain.services.event_delivery_service import WAITS, EventDeliveryService
from domain.services.shared.deliveries import DeliveryOutcome
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_messages
from entrypoints.lambdas.record_events import wiring


def record_events(event: SqsEvent, context: object) -> BatchResponse:
    return handle_events(event, wiring.build_event_delivery_service())


def handle_events(
    event: SqsEvent, event_delivery_service: EventDeliveryService, workers: int = 4
) -> BatchResponse:
    """Record facts, `workers` at a time, and send the parts of the windows that can close."""

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter(
            [event_delivery_service.deliver_event(record["body"], _count_of_waits(record))]
        )

    return handle_messages(event, deliver, DeliveryOutcome, workers)


def _count_of_waits(record: SqsRecord) -> int:
    """How often a close event has waited. SQS counts receives, which are for errors."""
    waits = record["messageAttributes"].get(WAITS)
    return 0 if waits is None else int(waits["stringValue"])
