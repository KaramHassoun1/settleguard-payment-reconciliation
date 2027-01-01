"""What happens to one delivered message, on in-memory ports."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date

import pytest

from application.codec import part_to_json, section_to_json, to_json
from application.deliveries import PERMANENT_ERRORS, Outcome
from application.messages import MAX_ATTRIBUTE_CHARS, REASON, can_carry
from application.parts import Part
from application.ports import OutgoingMessage
from application.use_cases.deliver_event import MAX_WAITS, WAITS, DeliverEvent, wait_seconds
from application.use_cases.handle_event import HandleEvent
from application.use_cases.record_fact import RecordFact
from application.use_cases.record_notice import RecordNotice
from application.waiting import Section, section_of
from domain.events import Notice, PaymentCaptured, SettlementRow, WindowClosed
from domain.matching import missing_in_settlement
from domain.payments import Change
from domain.refs import make_ref
from tests.assembly import close_window, deliver_part, post_facts, start_day
from tests.fakes import (
    WINDOW_DATE,
    InMemoryFactStore,
    InMemoryLedger,
    InMemoryNotices,
    RecordingSender,
    RefusingLedger,
    is_empty,
    stored,
)

CAPTURE = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosed("close", "w1", 1, 1, WINDOW_DATE)
NOTICE = Notice("N-12", date(2027, 1, 1), "New fee", "The fee for EUR is 3.1% + 0.30.")


class Delivery:
    """The stores and the two queues that messages are sent to."""

    def __init__(self) -> None:
        self.facts = InMemoryFactStore()
        self.ledger = InMemoryLedger()
        self.notices = InMemoryNotices()
        self.events = RecordingSender()
        self.dead_letters = RecordingSender()

    def closing_with(self, close: Callable[[WindowClosed], bool]) -> DeliverEvent:
        record_fact, record_notice = RecordFact(self.facts), RecordNotice(self.notices)
        handle_event = HandleEvent(record_fact, record_notice, close, start_day(self.ledger))
        return DeliverEvent(handle_event, self.events, self.dead_letters)

    def event(self, body: str, waits: int = 0) -> Outcome:
        close = close_window(self.facts, self.ledger, workers=1)
        return self.closing_with(close)(body, waits)

    def part(self, body: str) -> Outcome:
        return deliver_part(self.facts, self.ledger, self.dead_letters, workers=1)(body)

    def reason(self) -> str:
        [message] = self.dead_letters.messages
        return message.attributes[REASON]


class FailingLedger(InMemoryLedger):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def apply(self, change: Change) -> bool:
        raise self._error


def closed_delivery() -> Delivery:
    """A window of one capture and its row, frozen and not yet posted."""
    delivery = Delivery()
    delivery.facts = stored([CAPTURE, ROW])
    delivery.facts.mark_closed(CLOSE)
    return delivery


def test_the_wait_doubles_up_to_fifteen_minutes() -> None:
    assert [wait_seconds(n) for n in range(7)] == [30, 60, 120, 240, 480, 900, 900]
    assert 23.9 < sum(map(wait_seconds, range(MAX_WAITS))) / 3600 < 24.1


def test_a_fact_is_done_and_nothing_is_sent() -> None:
    delivery = Delivery()

    assert delivery.event(to_json(CAPTURE)) is Outcome.DONE

    assert delivery.facts.counts("w1") == (1, 0)
    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_notice_is_done_and_done_again() -> None:
    delivery = Delivery()

    assert delivery.event(to_json(NOTICE)) is Outcome.DONE
    assert delivery.event(to_json(NOTICE)) is Outcome.DONE

    assert delivery.notices.newest(None, None, 10) == [NOTICE]
    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_notice_with_the_id_of_another_one_is_a_dead_letter() -> None:
    delivery = Delivery()
    delivery.event(to_json(NOTICE))
    body = to_json(replace(NOTICE, text="The fee for EUR is 9.9%."))

    assert delivery.event(body) is Outcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert delivery.reason() == "FactConflict: notice N-12 is already recorded with other content"
    assert delivery.notices.newest(None, None, 10) == [NOTICE]


def test_a_close_without_its_facts_is_sent_again_with_a_delay() -> None:
    delivery = Delivery()
    body = to_json(CLOSE)

    assert delivery.event(body, waits=2) is Outcome.WAITING

    assert delivery.events.messages == [OutgoingMessage(body, 120, {WAITS: "3"})]
    assert delivery.dead_letters.messages == []


def test_the_last_wait_ends_in_a_dead_letter_without_a_count() -> None:
    delivery = Delivery()
    body = to_json(CLOSE)
    assert delivery.event(body, waits=MAX_WAITS - 1) is Outcome.WAITING

    assert delivery.event(body, waits=MAX_WAITS) is Outcome.DEAD_LETTERED

    assert len(delivery.events.messages) == 1
    [message] = delivery.dead_letters.messages
    assert message == OutgoingMessage(
        body, 0, {REASON: "still waiting for facts after 100 checks over about 24 hours"}
    )


def test_a_close_with_its_facts_is_done_however_long_it_waited() -> None:
    delivery = Delivery()
    delivery.facts = stored([CAPTURE, ROW])

    assert delivery.event(to_json(CLOSE), waits=MAX_WAITS) is Outcome.DONE

    assert len(delivery.ledger.entries()) == 2


@pytest.mark.parametrize("error", PERMANENT_ERRORS)
def test_a_permanent_error_is_a_dead_letter_with_its_reason(error: type[Exception]) -> None:
    delivery = Delivery()
    body = to_json(CLOSE)

    def close(event: WindowClosed) -> bool:
        raise error("it can never work")

    outcome = delivery.closing_with(close)(body, 3)

    assert outcome is Outcome.DEAD_LETTERED
    assert delivery.dead_letters.messages == [
        OutgoingMessage(body, 0, {REASON: f"{error.__name__}: it can never work"})
    ]
    assert delivery.events.messages == []


# The last four are permanent when a message is decoded, but a use case that raises one has a bug.
@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, RecursionError])
def test_an_unexpected_error_passes_through_and_sends_nothing(error: type[Exception]) -> None:
    delivery = Delivery()

    def close(event: WindowClosed) -> bool:
        raise error("bug")

    with pytest.raises(error, match="bug"):
        delivery.closing_with(close)(to_json(CLOSE), 0)

    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_reason_that_quotes_a_control_character_can_be_sent() -> None:
    delivery = Delivery()
    delivery.facts.mark_closed(WindowClosed("close", "w1", 0, 0, WINDOW_DATE))
    late = PaymentCaptured("late\u0001", "w1", make_ref(1), 1000, "USD", 30)

    assert delivery.event(to_json(late)) is Outcome.DEAD_LETTERED

    assert can_carry(delivery.reason())
    assert delivery.reason().startswith("LateFact: late\\x01 ")


def test_a_reason_that_quotes_a_huge_value_can_be_sent() -> None:
    delivery = Delivery()
    body = json.dumps(json.loads(to_json(CAPTURE)) | {"currency": "x" * 900_000})

    assert delivery.event(body) is Outcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert len(delivery.reason()) == MAX_ATTRIBUTE_CHARS
    assert delivery.reason().startswith("ValueError: unsupported currency: ")


def test_a_part_is_posted() -> None:
    delivery = closed_delivery()

    assert delivery.part(part_to_json(Part("w1", 0, 1))) is Outcome.DONE

    assert len(delivery.ledger.entries()) == 2
    assert delivery.facts.posted_parts("w1") == {Part("w1", 0, 1)}
    assert delivery.dead_letters.messages == []


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("not json", "JSONDecodeError"),
        (to_json(CLOSE), "ValueError"),
        ('{"type": "window_part"}', "TypeError"),
        pytest.param("[" * 100_000, "RecursionError", id="deep nesting"),
    ],
)
def test_an_unreadable_part_is_a_dead_letter(body: str, error: str) -> None:
    delivery = closed_delivery()

    assert delivery.part(body) is Outcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert delivery.reason().startswith(f"{error}: ")
    assert is_empty(delivery.ledger)


def test_a_part_that_contradicts_the_ledger_is_a_dead_letter() -> None:
    delivery = closed_delivery()
    delivery.ledger = RefusingLedger(CAPTURE.payment_ref)
    body = part_to_json(Part("w1", 0, 1))

    assert delivery.part(body) is Outcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert delivery.reason().startswith("PostingConflict: ")


@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, RecursionError])
def test_an_unexpected_error_in_a_part_passes_through_and_sends_nothing(
    error: type[Exception],
) -> None:
    delivery = closed_delivery()
    delivery.ledger = FailingLedger(error("bug"))

    with pytest.raises(error, match="bug"):
        delivery.part(part_to_json(Part("w1", 0, 1)))

    assert delivery.dead_letters.messages == []


# Sections of the waiting list, which come on the same queue


def test_a_section_is_flagged() -> None:
    delivery = Delivery()
    post_facts(delivery.ledger)([CAPTURE], [], WINDOW_DATE)
    body = section_to_json(Section(date(2027, 1, 8), section_of(CAPTURE.payment_ref)))

    assert delivery.part(body) is Outcome.DONE

    assert delivery.ledger.exceptions() == [missing_in_settlement(CAPTURE)]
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
    post_facts(delivery.ledger)([CAPTURE], [], WINDOW_DATE)
    body = json.dumps({"type": "waiting_section", **fields})

    assert delivery.part(body) is Outcome.DEAD_LETTERED

    assert delivery.dead_letters.messages[0].body == body
    assert re.match(error, delivery.reason())
    assert delivery.ledger.exceptions() == []
