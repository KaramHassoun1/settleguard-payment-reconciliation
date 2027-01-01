"""The function that Lambda calls with the messages of the parts queue."""

from collections import Counter

from application.deliveries import Outcome
from application.use_cases.deliver_part import DeliverPart
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_each
from entrypoints.lambdas.post_parts import wiring


def post_parts(event: SqsEvent, context: object) -> BatchResponse:
    return handle_parts(event, wiring.deliver_part())


def handle_parts(event: SqsEvent, deliver_part: DeliverPart) -> BatchResponse:
    """Post a part or flag a section, one message after the other."""

    def deliver(record: SqsRecord) -> Counter[str]:
        return Counter([deliver_part(record["body"])])

    return handle_each(event, deliver, Outcome)
