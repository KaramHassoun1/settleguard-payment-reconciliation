"""What happens to one delivered message, on in-memory ports."""

import json

import pytest

from settleguard.application.codec import part_to_json, to_json
from settleguard.application.deliveries import (
    MAX_WAITS,
    REASON,
    WAITS,
    Outcome,
    deliver_event,
    deliver_part,
    wait_seconds,
)
from settleguard.application.messages import MAX_ATTRIBUTE_CHARS, can_carry
from settleguard.application.parts import Part
from settleguard.application.ports import OutgoingMessage, PostResult
from settleguard.application.windows import close_window
from settleguard.application.worker import PERMANENT_ERRORS
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.journal import Entry
from settleguard.domain.refs import make_ref
from tests.fakes import (
    InMemoryFactStore,
    InMemoryLedger,
    RecordingSender,
    is_empty,
    stored,
)

CAPTURE = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosed("close", "w1", 1, 1)


class Delivery:
    """A fact store, a ledger and the two queues that messages are sent to."""

    def __init__(self) -> None:
        self.facts = InMemoryFactStore()
        self.ledger = InMemoryLedger()
        self.events = RecordingSender()
        self.dead_letters = RecordingSender()

    def close(self, event: WindowClosed) -> bool:
        return close_window(self.facts, self.ledger, event, workers=1)

    def event(self, body: str, waits: int = 0) -> Outcome:
        return deliver_event(body, waits, self.facts, self.close, self.events, self.dead_letters)

    def part(self, body: str) -> Outcome:
        return deliver_part(body, self.facts, self.ledger, self.dead_letters, workers=1)

    def reason(self) -> str:
        [message] = self.dead_letters.messages
        return message.attributes[REASON]


class FailingLedger(InMemoryLedger):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def post(self, entry: Entry) -> PostResult:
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

    outcome = deliver_event(body, 3, delivery.facts, close, delivery.events, delivery.dead_letters)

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
        deliver_event(
            to_json(CLOSE), 0, delivery.facts, close, delivery.events, delivery.dead_letters
        )

    assert delivery.events.messages == delivery.dead_letters.messages == []


def test_a_reason_that_quotes_a_control_character_can_be_sent() -> None:
    delivery = Delivery()
    delivery.facts.mark_closed(WindowClosed("close", "w1", 0, 0))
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
    # The same payment, captured with another amount in an earlier window.
    other = stored([PaymentCaptured("c0", "w0", make_ref(1), 500, "USD", 10)])
    assert close_window(other, delivery.ledger, WindowClosed("close0", "w0", 1, 0), workers=1)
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
