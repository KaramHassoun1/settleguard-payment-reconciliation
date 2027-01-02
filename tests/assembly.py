"""Builds use cases for the tests, from one fact store and one ledger that play every role.

Without a calendar, no day has started. Without a store for notices, they are not kept.
"""

from collections.abc import Callable

from domain.models.parts import FACTS_PER_PART
from domain.models.waiting import WAITING_DAYS
from domain.ports.calendar import Calendar
from domain.ports.notices import NoticeRecorder
from domain.ports.queues import MessageQueue, MessageSender
from domain.services.close_in_parts import CloseInParts
from domain.services.close_window import CloseWindow
from domain.services.deliver_event import DeliverEvent
from domain.services.deliver_part import DeliverPart
from domain.services.drain_queue import DrainQueue
from domain.services.flag_payment import FlagPayment
from domain.services.flag_section import FlagSection
from domain.services.handle_event import HandleEvent
from domain.services.post_facts import PostFacts
from domain.services.post_part import PostPart
from domain.services.reconcile_payment import ReconcilePayment
from domain.services.record_fact import RecordFact
from domain.services.record_notice import RecordNotice
from domain.services.start_day import StartDay
from domain.services.start_day_in_sections import StartDayInSections
from external.dynamodb.adapters.exceptions import DynamoExceptions
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from external.dynamodb.adapters.notices import DynamoNotices
from tests.fakes import (
    InMemoryCalendar,
    InMemoryExceptions,
    InMemoryFactStore,
    InMemoryLedger,
    InMemoryNotices,
)

AnyFactStore = InMemoryFactStore | DynamoFactStore
AnyLedger = InMemoryLedger | DynamoLedger
AnyExceptions = InMemoryExceptions | DynamoExceptions
AnyNotices = InMemoryNotices | DynamoNotices


def post_facts(
    ledger: AnyLedger,
    workers: int = 8,
    calendar: Calendar | None = None,
    waiting_days: int = WAITING_DAYS,
) -> PostFacts:
    reconcile = ReconcilePayment(ledger, ledger, ledger)
    calendar = calendar or InMemoryCalendar()
    return PostFacts(reconcile, FlagPayment(ledger), calendar, waiting_days, workers)


def start_day(
    ledger: AnyLedger,
    calendar: Calendar | None = None,
    workers: int = 8,
    waiting_days: int = WAITING_DAYS,
) -> StartDay:
    flag_section = FlagSection(ledger, FlagPayment(ledger), waiting_days, workers)
    return StartDay(calendar or InMemoryCalendar(), flag_section)


def close_window(
    facts: AnyFactStore, ledger: AnyLedger, workers: int = 8, calendar: Calendar | None = None
) -> CloseWindow:
    return CloseWindow(facts, facts, facts, post_facts(ledger, workers, calendar))


def close_in_parts(
    facts: AnyFactStore, parts: MessageSender, facts_per_part: int = FACTS_PER_PART
) -> CloseInParts:
    return CloseInParts(facts, facts, parts, facts_per_part)


def post_part(
    facts: AnyFactStore, ledger: AnyLedger, workers: int = 8, calendar: Calendar | None = None
) -> PostPart:
    return PostPart(facts, facts, facts, post_facts(ledger, workers, calendar))


def deliver_event(
    facts: AnyFactStore,
    events: MessageSender,
    parts: MessageSender,
    dead_letters: MessageSender,
    facts_per_part: int = FACTS_PER_PART,
    calendar: Calendar | None = None,
    notices: NoticeRecorder | None = None,
) -> DeliverEvent:
    """For a function with a time limit, which hands on windows and days in parts."""
    close = close_in_parts(facts, parts, facts_per_part)
    in_sections = StartDayInSections(calendar or InMemoryCalendar(), parts)
    record_notice = RecordNotice(notices or InMemoryNotices())
    handle_event = HandleEvent(RecordFact(facts), record_notice, close, in_sections)
    return DeliverEvent(handle_event, events, dead_letters)


def deliver_part(
    facts: AnyFactStore,
    ledger: AnyLedger,
    dead_letters: MessageSender,
    workers: int = 8,
    calendar: Calendar | None = None,
) -> DeliverPart:
    flag_section = FlagSection(ledger, FlagPayment(ledger), workers=workers)
    return DeliverPart(post_part(facts, ledger, workers, calendar), flag_section, dead_letters)


def drain_queue(
    queue: MessageQueue,
    facts: AnyFactStore,
    ledger: AnyLedger,
    workers: int = 8,
    hook: Callable[[str], None] | None = None,
    calendar: Calendar | None = None,
) -> DrainQueue:
    """The worker for a queue, which closes each window and starts each day in one go."""
    # One for both, so that a window sees the days that the same worker has started.
    calendar = calendar or InMemoryCalendar()
    close = close_window(facts, ledger, workers, calendar)
    record_notice = RecordNotice(InMemoryNotices())
    in_one_go = start_day(ledger, calendar, workers)
    handle_event = HandleEvent(RecordFact(facts), record_notice, close, in_one_go)
    if hook is None:
        return DrainQueue(queue, handle_event)
    return DrainQueue(queue, handle_event, hook)
