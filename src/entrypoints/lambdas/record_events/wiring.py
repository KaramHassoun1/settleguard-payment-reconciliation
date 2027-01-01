"""Gives `record_events` its use case, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from adapters import aws
from adapters.dynamodb.calendar import DynamoCalendar
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.notices import DynamoNotices
from adapters.sqs.sender import SqsSender
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.deliver_event import DeliverEvent
from application.use_cases.handle_event import HandleEvent
from application.use_cases.record_fact import RecordFact
from application.use_cases.record_notice import RecordNotice
from application.use_cases.start_day_in_sections import StartDayInSections
from entrypoints.lambdas import settings


@cache
def deliver_event() -> DeliverEvent:
    sqs = aws.sqs_client()
    dynamodb, table = aws.dynamodb_client(), settings.read(settings.TABLE_NAME)
    facts = DynamoFactStore(dynamodb, table)
    calendar = DynamoCalendar(dynamodb, table)
    notices = DynamoNotices(dynamodb, table)
    events = SqsSender(sqs, settings.read(settings.EVENTS_QUEUE_URL))
    parts = SqsSender(sqs, settings.read(settings.PARTS_QUEUE_URL))
    dead_letters = SqsSender(sqs, settings.read(settings.EVENTS_DEAD_LETTERS_URL))
    close = CloseInParts(windows=facts, progress=facts, parts=parts)
    start_day = StartDayInSections(calendar=calendar, sections=parts)
    handle_event = HandleEvent(
        record_fact=RecordFact(facts=facts),
        record_notice=RecordNotice(notices=notices),
        close=close,
        start_day=start_day,
    )
    return DeliverEvent(handle_event=handle_event, events=events, dead_letters=dead_letters)
