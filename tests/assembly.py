"""Builds use cases for the tests, from one fact store and one ledger that play every role.

Without a calendar, no day has started. Without a store for notices, they are not kept.
"""

from collections.abc import Callable

from domain.models.waiting_section import WAITING_DAYS
from domain.models.window_part import FACTS_PER_PART
from domain.ports.calendar_port import CalendarPort
from domain.ports.message_queue_port import MessageQueuePort
from domain.ports.message_sender_port import MessageSenderPort
from domain.ports.notice_recorder_port import NoticeRecorderPort
from domain.services.day_start_in_sections_service import DayStartInSectionsService
from domain.services.day_start_service import DayStartService
from domain.services.event_delivery_service import EventDeliveryService
from domain.services.event_handling_service import EventHandlingService
from domain.services.fact_posting_service import FactPostingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.overdue_section_service import OverdueSectionService
from domain.services.payment_reconciliation_service import PaymentReconciliationService
from domain.services.queue_draining_service import QueueDrainingService
from domain.services.window_closing_in_parts_service import WindowClosingInPartsService
from domain.services.window_closing_service import WindowClosingService
from domain.services.window_part_delivery_service import WindowPartDeliveryService
from domain.services.window_part_posting_service import WindowPartPostingService
from external.dynamodb.adapters.exception_dynamodb_adapter import ExceptionDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from tests.fakes import (
    CalendarInMemoryAdapter,
    ExceptionInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    NoticeInMemoryAdapter,
)

AnyFactStore = FactInMemoryAdapter | FactDynamoDbAdapter
AnyLedger = LedgerInMemoryAdapter | LedgerDynamoDbAdapter
AnyExceptions = ExceptionInMemoryAdapter | ExceptionDynamoDbAdapter
AnyNotices = NoticeInMemoryAdapter | NoticeDynamoDbAdapter


def build_fact_posting_service(
    ledger: AnyLedger,
    workers: int = 8,
    calendar: CalendarPort | None = None,
    waiting_days: int = WAITING_DAYS,
) -> FactPostingService:
    payment_reconciliation_service = PaymentReconciliationService(ledger, ledger, ledger)
    calendar = calendar or CalendarInMemoryAdapter()
    return FactPostingService(
        payment_reconciliation_service,
        OverduePaymentService(ledger),
        calendar,
        waiting_days,
        workers,
    )


def build_day_start_service(
    ledger: AnyLedger,
    calendar: CalendarPort | None = None,
    workers: int = 8,
    waiting_days: int = WAITING_DAYS,
) -> DayStartService:
    overdue_section_service = OverdueSectionService(
        ledger, OverduePaymentService(ledger), waiting_days, workers
    )
    return DayStartService(calendar or CalendarInMemoryAdapter(), overdue_section_service)


def build_window_closing_service(
    facts: AnyFactStore, ledger: AnyLedger, workers: int = 8, calendar: CalendarPort | None = None
) -> WindowClosingService:
    return WindowClosingService(
        facts, facts, facts, build_fact_posting_service(ledger, workers, calendar)
    )


def build_window_closing_in_parts_service(
    facts: AnyFactStore, parts: MessageSenderPort, facts_per_part: int = FACTS_PER_PART
) -> WindowClosingInPartsService:
    return WindowClosingInPartsService(facts, facts, parts, facts_per_part)


def build_window_part_posting_service(
    facts: AnyFactStore, ledger: AnyLedger, workers: int = 8, calendar: CalendarPort | None = None
) -> WindowPartPostingService:
    return WindowPartPostingService(
        facts, facts, facts, build_fact_posting_service(ledger, workers, calendar)
    )


def build_event_delivery_service(
    facts: AnyFactStore,
    events: MessageSenderPort,
    parts: MessageSenderPort,
    dead_letters: MessageSenderPort,
    facts_per_part: int = FACTS_PER_PART,
    calendar: CalendarPort | None = None,
    notices: NoticeRecorderPort | None = None,
) -> EventDeliveryService:
    """For a function with a time limit, which hands on windows and days in parts."""
    window_closing_in_parts_service = build_window_closing_in_parts_service(
        facts, parts, facts_per_part
    )
    day_start_in_sections_service = DayStartInSectionsService(
        calendar or CalendarInMemoryAdapter(), parts
    )
    notice_recording_service = NoticeRecordingService(notices or NoticeInMemoryAdapter())
    event_handling_service = EventHandlingService(
        FactRecordingService(facts),
        notice_recording_service,
        window_closing_in_parts_service.close_window,
        day_start_in_sections_service.start_day,
    )
    return EventDeliveryService(event_handling_service, events, dead_letters)


def build_window_part_delivery_service(
    facts: AnyFactStore,
    ledger: AnyLedger,
    dead_letters: MessageSenderPort,
    workers: int = 8,
    calendar: CalendarPort | None = None,
) -> WindowPartDeliveryService:
    overdue_section_service = OverdueSectionService(
        ledger, OverduePaymentService(ledger), workers=workers
    )
    return WindowPartDeliveryService(
        build_window_part_posting_service(facts, ledger, workers, calendar),
        overdue_section_service,
        dead_letters,
    )


def build_queue_draining_service(
    queue: MessageQueuePort,
    facts: AnyFactStore,
    ledger: AnyLedger,
    workers: int = 8,
    hook: Callable[[str], None] | None = None,
    calendar: CalendarPort | None = None,
) -> QueueDrainingService:
    """The worker for a queue, which closes each window and starts each day in one go."""
    # One for both, so that a window sees the days that the same worker has started.
    calendar = calendar or CalendarInMemoryAdapter()
    window_closing_service = build_window_closing_service(facts, ledger, workers, calendar)
    notice_recording_service = NoticeRecordingService(NoticeInMemoryAdapter())
    day_start_service = build_day_start_service(ledger, calendar, workers)
    event_handling_service = EventHandlingService(
        FactRecordingService(facts),
        notice_recording_service,
        window_closing_service.close_window,
        day_start_service.start_day,
    )
    if hook is None:
        return QueueDrainingService(queue, event_handling_service)
    return QueueDrainingService(queue, event_handling_service, hook)
