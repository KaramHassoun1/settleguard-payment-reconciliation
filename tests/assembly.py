"""Builds use cases for the tests, from one fact store and one ledger that play every role."""

from collections.abc import Callable

from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from application.parts import FACTS_PER_PART
from application.ports import MessageQueue, MessageSender
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.close_window import CloseWindow
from application.use_cases.drain_queue import DrainQueue
from application.use_cases.handle_event import HandleEvent
from application.use_cases.post_part import PostPart
from application.use_cases.record_fact import RecordFact
from tests.fakes import InMemoryFactStore, InMemoryLedger

AnyFactStore = InMemoryFactStore | DynamoFactStore
AnyLedger = InMemoryLedger | DynamoLedger


def close_window(facts: AnyFactStore, ledger: AnyLedger, workers: int = 8) -> CloseWindow:
    return CloseWindow(facts, facts, ledger, ledger, workers)


def close_in_parts(
    facts: AnyFactStore, parts: MessageSender, facts_per_part: int = FACTS_PER_PART
) -> CloseInParts:
    return CloseInParts(facts, facts, parts, facts_per_part)


def post_part(facts: AnyFactStore, ledger: AnyLedger, workers: int = 8) -> PostPart:
    return PostPart(facts, facts, facts, ledger, ledger, workers)


def drain_queue(
    queue: MessageQueue,
    facts: AnyFactStore,
    ledger: AnyLedger,
    workers: int = 8,
    hook: Callable[[str], None] | None = None,
) -> DrainQueue:
    """The worker for a queue, which closes each window in one go."""
    handle_event = HandleEvent(RecordFact(facts), close_window(facts, ledger, workers))
    if hook is None:
        return DrainQueue(queue, handle_event)
    return DrainQueue(queue, handle_event, hook)
