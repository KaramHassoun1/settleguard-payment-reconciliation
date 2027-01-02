"""What happens to one delivered message, on in-memory ports."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date

import pytest

from domain.models.events import Notice, PaymentCapturedEvent, SettlementRow, WindowClosedEvent
from domain.models.message import MAX_ATTRIBUTE_CHARS, REASON, OutgoingMessage, can_carry
from domain.models.message_codec import event_to_json, part_to_json, section_to_json
from domain.models.payment_card import PaymentChange
from domain.models.payment_match import build_missing_in_settlement_exception
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import WaitingSection, calculate_section
from domain.models.window_part import WindowPart
from domain.services.event_delivery_service import (
    MAX_WAITS,
    WAITS,
    EventDeliveryService,
    calculate_wait_seconds,
)
from domain.services.event_handling_service import EventHandlingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.shared.deliveries import PERMANENT_ERRORS, DeliveryOutcome
from tests.assembly import (
    build_day_start_service,
    build_fact_posting_service,
    build_window_closing_service,
    build_window_part_delivery_service,
)
from tests.fakes import (
    WINDOW_DATE,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    MessageInMemoryAdapter,
    NoticeInMemoryAdapter,
    RefusingLedger,
    is_empty,
    stored,
)

CAPTURE = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosedEvent("close", "w1", 1, 1, WINDOW_DATE)
NOTICE = Notice("N-12", date(2027, 1, 1), "New fee", "The fee for EUR is 3.1% + 0.30.")


class Delivery:
    """The stores and the two queues that messages are sent to."""

    def __init__(self) -> None:
        self.facts = FactInMemoryAdapter()
        self.ledger = LedgerInMemoryAdapter()
        self.notices = NoticeInMemoryAdapter()
        self.events = MessageInMemoryAdapter()
        self.dead_letters = MessageInMemoryAdapter()

    def closing_with(self, close: Callable[[WindowClosedEvent], bool]) -> EventDeliveryService:
        record_fact, record_notice = (
            FactRecordingService(self.facts),
            NoticeRecordingService(self.notices),
        )
        event_handling_service = EventHandlingService(
            record_fact, record_notice, close, build_day_start_service(self.ledger).start_day
        )
        return EventDeliveryService(event_handling_service, self.events, self.dead_letters)

    def event(self, body: str, waits: int = 0) -> DeliveryOutcome:
        window_closing_service = build_window_closing_service(self.facts, self.ledger, workers=1)
        return self.closing_with(window_closing_service.close_window).deliver_event(body, waits)

    def part(self, body: str) -> DeliveryOutcome:
        return build_window_part_delivery_service(
            self.facts, self.ledger, self.dead_letters, workers=1
        ).deliver_part(body)

    def reason(self) -> str:
        [message] = self.dead_letters.messages
        return message.attributes[REASON]


class FailingLedger(LedgerInMemoryAdapter):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def apply_payment_change(self, change: PaymentChange) -> bool:
        raise self._error


def closed_delivery() -> Delivery:
    """A window of one capture and its row, frozen and not yet posted."""
    delivery = Delivery()
    delivery.facts = stored([CAPTURE, ROW])
    delivery.facts.mark_window_closed(CLOSE)
    return delivery


def test_the_wait_doubles_up_to_fifteen_minutes() -> None:
    assert [calculate_wait_seconds(n) for n in range(7)] == [30, 60, 120, 240, 480, 900, 900]
    assert 23.9 < sum(map(calculate_wait_seconds, range(MAX_WAITS))) / 3600 < 24.1


def test_a_fact_is_done_and_nothing_is_sent() -> None:
    delivery = Delivery()

    assert delivery.event(event_to_json(CAPTURE)) is DeliveryOutcome.DONE

    assert delivery.facts.get_fact_counts("w1") == (1, 0)
    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_notice_is_done_and_done_again() -> None:
    delivery = Delivery()

    assert delivery.event(event_to_json(NOTICE)) is DeliveryOutcome.DONE
    assert delivery.event(event_to_json(NOTICE)) is DeliveryOutcome.DONE

    assert delivery.notices.list_newest_notices(None, None, 10) == [NOTICE]
    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_notice_with_the_id_of_another_one_is_a_dead_letter() -> None:
    delivery = Delivery()
    delivery.event(event_to_json(NOTICE))
    body = event_to_json(replace(NOTICE, text="The fee for EUR is 9.9%."))

    assert delivery.event(body) is DeliveryOutcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert (
        delivery.reason() == "FactConflictError: notice N-12 is already recorded with other content"
    )
    assert delivery.notices.list_newest_notices(None, None, 10) == [NOTICE]


def test_a_close_without_its_facts_is_sent_again_with_a_delay() -> None:
    delivery = Delivery()
    body = event_to_json(CLOSE)

    assert delivery.event(body, waits=2) is DeliveryOutcome.WAITING

    assert delivery.events.messages == [OutgoingMessage(body, 120, {WAITS: "3"})]
    assert delivery.dead_letters.messages == []


def test_the_last_wait_ends_in_a_dead_letter_without_a_count() -> None:
    delivery = Delivery()
    body = event_to_json(CLOSE)
    assert delivery.event(body, waits=MAX_WAITS - 1) is DeliveryOutcome.WAITING

    assert delivery.event(body, waits=MAX_WAITS) is DeliveryOutcome.DEAD_LETTERED

    assert len(delivery.events.messages) == 1
    [message] = delivery.dead_letters.messages
    assert message == OutgoingMessage(
        body, 0, {REASON: "still waiting for facts after 100 checks over about 24 hours"}
    )


def test_a_close_with_its_facts_is_done_however_long_it_waited() -> None:
    delivery = Delivery()
    delivery.facts = stored([CAPTURE, ROW])

    assert delivery.event(event_to_json(CLOSE), waits=MAX_WAITS) is DeliveryOutcome.DONE

    assert len(delivery.ledger.list_entries()) == 2


@pytest.mark.parametrize("error", PERMANENT_ERRORS)
def test_a_permanent_error_is_a_dead_letter_with_its_reason(error: type[Exception]) -> None:
    delivery = Delivery()
    body = event_to_json(CLOSE)

    def close(event: WindowClosedEvent) -> bool:
        raise error("it can never work")

    outcome = delivery.closing_with(close).deliver_event(body, 3)

    assert outcome is DeliveryOutcome.DEAD_LETTERED
    assert delivery.dead_letters.messages == [
        OutgoingMessage(body, 0, {REASON: f"{error.__name__}: it can never work"})
    ]
    assert delivery.events.messages == []


# The last four are permanent when a message is decoded, but a use case that raises one has a bug.
@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, RecursionError])
def test_an_unexpected_error_passes_through_and_sends_nothing(error: type[Exception]) -> None:
    delivery = Delivery()

    def close(event: WindowClosedEvent) -> bool:
        raise error("bug")

    with pytest.raises(error, match="bug"):
        delivery.closing_with(close).deliver_event(event_to_json(CLOSE), 0)

    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_reason_that_quotes_a_control_character_can_be_sent() -> None:
    delivery = Delivery()
    delivery.facts.mark_window_closed(WindowClosedEvent("close", "w1", 0, 0, WINDOW_DATE))
    late = PaymentCapturedEvent("late\u0001", "w1", make_ref(1), 1000, "USD", 30)

    assert delivery.event(event_to_json(late)) is DeliveryOutcome.DEAD_LETTERED

    assert can_carry(delivery.reason())
    assert delivery.reason().startswith("FactTooLateError: late\\x01 ")


def test_a_reason_that_quotes_a_huge_value_can_be_sent() -> None:
    delivery = Delivery()
    body = json.dumps(json.loads(event_to_json(CAPTURE)) | {"currency": "x" * 900_000})

    assert delivery.event(body) is DeliveryOutcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert len(delivery.reason()) == MAX_ATTRIBUTE_CHARS
    assert delivery.reason().startswith("ValueError: unsupported currency: ")


def test_a_part_is_posted() -> None:
    delivery = closed_delivery()

    assert delivery.part(part_to_json(WindowPart("w1", 0, 1))) is DeliveryOutcome.DONE

    assert len(delivery.ledger.list_entries()) == 2
    assert delivery.facts.list_posted_parts("w1") == {WindowPart("w1", 0, 1)}
    assert delivery.dead_letters.messages == []


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("not json", "JSONDecodeError"),
        (event_to_json(CLOSE), "ValueError"),
        ('{"type": "window_part"}', "TypeError"),
        pytest.param("[" * 100_000, "RecursionError", id="deep nesting"),
    ],
)
def test_an_unreadable_part_is_a_dead_letter(body: str, error: str) -> None:
    delivery = closed_delivery()

    assert delivery.part(body) is DeliveryOutcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert delivery.reason().startswith(f"{error}: ")
    assert is_empty(delivery.ledger)


def test_a_part_that_contradicts_the_ledger_is_a_dead_letter() -> None:
    delivery = closed_delivery()
    delivery.ledger = RefusingLedger(CAPTURE.payment_ref)
    body = part_to_json(WindowPart("w1", 0, 1))

    assert delivery.part(body) is DeliveryOutcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert delivery.reason().startswith("PostingConflictError: ")


@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, RecursionError])
def test_an_unexpected_error_in_a_part_passes_through_and_sends_nothing(
    error: type[Exception],
) -> None:
    delivery = closed_delivery()
    delivery.ledger = FailingLedger(error("bug"))

    with pytest.raises(error, match="bug"):
        delivery.part(part_to_json(WindowPart("w1", 0, 1)))

    assert delivery.dead_letters.messages == []


# Sections of the waiting list, which come on the same queue


def test_a_section_is_flagged() -> None:
    delivery = Delivery()
    build_fact_posting_service(delivery.ledger).post_facts([CAPTURE], [], WINDOW_DATE)
    body = section_to_json(WaitingSection(date(2027, 1, 8), calculate_section(CAPTURE.payment_ref)))

    assert delivery.part(body) is DeliveryOutcome.DONE

    assert delivery.ledger.list_open_exceptions() == [
        build_missing_in_settlement_exception(CAPTURE)
    ]
    assert delivery.dead_letters.messages == []


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"day": "2027-01-08", "index": 16}, "ValueError: index "),
        ({"day": "2027-01-08", "index": -1}, "ValueError: index "),
        ({"day": "2027-01-08", "index": None}, "TypeError: index "),
        ({"index": 0}, "TypeError: .*'day'"),
    ],
)
def test_an_unreadable_section_is_a_dead_letter(fields: dict[str, object], error: str) -> None:
    delivery = Delivery()
    # A payment that a section of 8 January would flag, if it were read.
    build_fact_posting_service(delivery.ledger).post_facts([CAPTURE], [], WINDOW_DATE)
    body = json.dumps({"type": "waiting_section", **fields})

    assert delivery.part(body) is DeliveryOutcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert re.match(error, delivery.reason())
    assert delivery.ledger.list_open_exceptions() == []
