"""Gives `record_events` its service, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from config import settings
from domain.services.day_start_in_sections_service import DayStartInSectionsService
from domain.services.event_delivery_service import EventDeliveryService
from domain.services.event_handling_service import EventHandlingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.window_closing_in_parts_service import WindowClosingInPartsService
from external.aws import client as aws
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from external.sqs.adapters.message_sqs_adapter import MessageSqsAdapter


@cache
def build_event_delivery_service() -> EventDeliveryService:
    sqs_client = aws.build_sqs_client()
    dynamodb_client, table_name = (
        aws.build_dynamodb_client(),
        settings.read_setting(settings.TABLE_NAME),
    )
    fact_dynamodb_adapter = FactDynamoDbAdapter(dynamodb_client, table_name)
    calendar_dynamodb_adapter = CalendarDynamoDbAdapter(dynamodb_client, table_name)
    notice_dynamodb_adapter = NoticeDynamoDbAdapter(dynamodb_client, table_name)
    event_sender = MessageSqsAdapter(sqs_client, settings.read_setting(settings.EVENTS_QUEUE_URL))
    part_sender = MessageSqsAdapter(sqs_client, settings.read_setting(settings.PARTS_QUEUE_URL))
    dead_letter_sender = MessageSqsAdapter(
        sqs_client, settings.read_setting(settings.EVENTS_DEAD_LETTERS_URL)
    )
    window_closing_in_parts_service = WindowClosingInPartsService(
        window_state_port=fact_dynamodb_adapter,
        window_part_progress_port=fact_dynamodb_adapter,
        part_sender_port=part_sender,
    )
    day_start_in_sections_service = DayStartInSectionsService(
        calendar_port=calendar_dynamodb_adapter, section_sender_port=part_sender
    )
    event_handling_service = EventHandlingService(
        fact_recording_service=FactRecordingService(fact_recorder_port=fact_dynamodb_adapter),
        notice_recording_service=NoticeRecordingService(
            notice_recorder_port=notice_dynamodb_adapter
        ),
        close_window=window_closing_in_parts_service.close_window,
        start_day=day_start_in_sections_service.start_day,
    )
    return EventDeliveryService(
        event_handling_service=event_handling_service,
        event_sender_port=event_sender,
        dead_letter_sender_port=dead_letter_sender,
    )
