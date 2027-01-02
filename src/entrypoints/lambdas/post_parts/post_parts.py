"""The function that Lambda calls with the messages of the parts queue."""

from collections import Counter

from domain.services.shared.deliveries import DeliveryOutcome
from domain.services.window_part_delivery_service import WindowPartDeliveryService
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_messages
from entrypoints.lambdas.post_parts import wiring


def post_parts(event: SqsEvent, context: object) -> BatchResponse:
    return handle_parts(event, wiring.build_window_part_delivery_service())


def handle_parts(
    event: SqsEvent, window_part_delivery_service: WindowPartDeliveryService
) -> BatchResponse:
    """Post a part or flag a section, one message after the other."""

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([window_part_delivery_service.deliver_part(record["body"])])

    return handle_messages(event, deliver, DeliveryOutcome)
