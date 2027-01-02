"""The queue loop, on in-memory ports."""

import json
import re
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from domain.models.codec import to_json
from domain.models.events import (
    MAX_AMOUNT_MINOR,
    MAX_ID_BYTES,
    DayStarted,
    Event,
    Evidence,
    PaymentCaptured,
    SettlementRow,
    WindowClosed,
)
from domain.models.matching import ReasonCode, ReconException, missing_in_settlement
from domain.models.payments import Change
from domain.models.refs import make_ref
from domain.services.drain_queue import DrainReport
from domain.services.handle_event import HandleEvent
from domain.services.record_fact import RecordFact
from domain.services.record_notice import RecordNotice
from domain.services.shared.deliveries import PERMANENT_ERRORS, dead_letter_reason
from external.sqlite.adapters.queue import SqliteQueue
from synthetic.generator import generate
from tests.assembly import close_window, drain_queue, start_day
from tests.fakes import (
    WINDOW_DATE,
    InMemoryCalendar,
    InMemoryFactStore,
    InMemoryLedger,
    InMemoryNotices,
    InMemoryQueue,
    RefusingLedger,
    digest_of,
)

FIRST = generate(1, 20, window_id="w1")
SECOND = generate(2, 20, window_id="w2", first_ref=1000)


class Books:
    """A queue, a fact store, a ledger and a calendar that live as long as each other."""

    def __init__(self, ledger: InMemoryLedger | None = None) -> None:
        self.queue = InMemoryQueue()
        self.facts = InMemoryFactStore()
        self.ledger = ledger or InMemoryLedger()
        self.calendar = InMemoryCalendar()

    def drain(self, events: Iterable[Event] = ()) -> DrainReport:
        self.queue.send(map(to_json, events))
        return drain_queue(self.queue, self.facts, self.ledger, calendar=self.calendar)()

    def errors(self) -> list[str]:
        return [error.partition(":")[0] for _, error in self.queue.dead_letters()]


class BrokenLedger(InMemoryLedger):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.broken = True
        self._error = error or RuntimeError("ledger is down")

    def apply(self, change: Change) -> bool:
        if self.broken:
            raise self._error
        return super().apply(change)


def test_a_complete_window_is_processed() -> None:
    books = Books()

    report = books.drain(FIRST.events())

    assert report == DrainReport(processed=len(FIRST.events()), dead_lettered=0, waiting=0)
    assert set(books.ledger.exceptions()) == FIRST.answer_key
    assert books.queue.pending() == 0


def test_a_late_fact_is_dead_lettered_and_changes_nothing() -> None:
    books = Books()
    books.drain(FIRST.events())
    before = digest_of(books.ledger)
    late = PaymentCaptured("late", "w1", make_ref(9999), 500, "USD", 10)

    report = books.drain([late])

    assert report == DrainReport(processed=0, dead_lettered=1, waiting=0)
    assert books.errors() == ["LateFact"]
    assert digest_of(books.ledger) == before


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("not json", "JSONDecodeError"),
        ('{"type": "unknown"}', "ValueError"),
        ('{"type": "window_closed"}', "TypeError"),
    ],
)
def test_an_unreadable_body_is_dead_lettered_and_the_rest_processed(body: str, error: str) -> None:
    books = Books()
    books.queue.send([body])

    report = books.drain(FIRST.events())

    assert report == DrainReport(processed=len(FIRST.events()), dead_lettered=1, waiting=0)
    assert books.queue.dead_letters()[0][0] == body
    assert books.errors() == [error]


def row_json(**changes: object) -> str:
    row = SettlementRow("bad", "w1", make_ref(1), 1000, 30, 970, "USD")
    return json.dumps({"type": "settlement_row", **asdict(row), **changes})


@pytest.mark.parametrize(
    ("body", "error"),
    [
        pytest.param(row_json(gross_minor=MAX_AMOUNT_MINOR + 1), "ValueError", id="amount"),
        pytest.param(row_json(event_id="x" * (MAX_ID_BYTES + 1)), "ValueError", id="event ID"),
        pytest.param(row_json(payment_ref="\ud800"), "ValueError", id="surrogate in a value"),
        # The error quotes the name, so the reason itself has to be made storable.
        pytest.param(row_json(**{"\ud800": 1}), "TypeError", id="surrogate in a name"),
        pytest.param("[" * 100_000, "RecursionError", id="deep nesting"),
    ],
)
def test_a_malformed_row_does_not_block_the_durable_queue(
    body: str, error: str, tmp_path: Path
) -> None:
    ledger = InMemoryLedger()
    with closing(SqliteQueue(tmp_path / "queue.db")) as queue:
        queue.send([body, *map(to_json, FIRST.events())])

        report = drain_queue(queue, InMemoryFactStore(), ledger)()

        assert report == DrainReport(processed=len(FIRST.events()), dead_lettered=1, waiting=0)
        [(dead_body, reason)] = queue.dead_letters()
    assert dead_body == body
    assert reason.startswith(f"{error}: ")
    assert set(ledger.exceptions()) == FIRST.answer_key


def test_a_reused_event_id_is_dead_lettered() -> None:
    books = Books()
    capture = FIRST.captures[0]
    other = PaymentCaptured(capture.event_id, "w1", make_ref(9999), 500, "USD", 10)

    assert books.drain([capture, other]).dead_lettered == 1
    assert books.errors() == ["FactConflict"]


def test_an_overflowing_window_is_dead_lettered() -> None:
    books = Books()
    close = WindowClosed("close", "w1", 0, 0, WINDOW_DATE)

    assert books.drain([FIRST.captures[0], close]).dead_lettered == 1
    assert books.errors() == ["WindowOverflow"]


def test_a_payment_already_settled_elsewhere_is_reported_and_not_dead_lettered() -> None:
    def window(window_id: str) -> list[Event]:
        ref = make_ref(1)
        return [
            PaymentCaptured(f"{window_id}-c", window_id, ref, 1000, "USD", 30),
            SettlementRow(f"{window_id}-r", window_id, ref, 1000, 30, 970, "USD"),
            WindowClosed(f"{window_id}-close", window_id, 1, 1, WINDOW_DATE),
        ]

    books = Books()

    report = books.drain(window("w1") + window("w2"))

    assert report == DrainReport(processed=6, dead_lettered=0, waiting=0)
    captures = (Evidence("w1", "w1-c"), Evidence("w2", "w2-c"))
    rows = (Evidence("w1", "w1-r"), Evidence("w2", "w2-r"))
    assert set(books.ledger.exceptions()) == {
        ReconException("w2", ReasonCode.DUPLICATE_CAPTURE, captures),
        ReconException("w2", ReasonCode.DUPLICATE_ROW, rows),
    }


def test_a_window_that_contradicts_the_ledger_is_dead_lettered() -> None:
    books = Books(RefusingLedger(FIRST.captures[0].payment_ref))

    report = books.drain(FIRST.events())

    assert report == DrainReport(len(FIRST.events()) - 1, dead_lettered=1, waiting=0)
    assert books.errors() == ["PostingConflict"]


SALE = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
SALE_CLOSE = WindowClosed("close", "w1", 1, 0, date(2027, 1, 1))


@pytest.mark.parametrize("window_first", [True, False])
def test_a_day_flags_a_payment_in_the_same_queue(window_first: bool) -> None:
    window: list[Event] = [SALE, SALE_CLOSE]
    day = DayStarted(date(2027, 1, 8))
    books = Books()

    report = books.drain([*window, day] if window_first else [day, *window])

    assert report == DrainReport(processed=3, dead_lettered=0, waiting=0)
    assert books.ledger.exceptions() == [missing_in_settlement(SALE)]
    assert books.ledger.waiting() == set()
    assert books.calendar.latest() == day.day


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        pytest.param({"day": "08.01.2027"}, "ValueError", id="other-format"),
        pytest.param({"day": "2027-01-08T06:00:00+02:00"}, "ValueError", id="other-offset"),
        pytest.param({"day": "2027-01-08T06:00:00"}, "ValueError", id="no-offset"),
        pytest.param({"day": "1999-01-01"}, "ValueError", id="before-2000"),
        pytest.param({}, "TypeError", id="missing"),
        pytest.param({"day": None}, "TypeError", id="null"),
    ],
)
def test_a_malformed_day_is_dead_lettered_and_flags_nothing(
    fields: dict[str, object], error: str
) -> None:
    books = Books()
    books.drain([SALE, SALE_CLOSE])
    before = digest_of(books.ledger)
    body = json.dumps({"type": "day_started", **fields})
    books.queue.send([body])

    report = books.drain()

    assert report == DrainReport(processed=0, dead_lettered=1, waiting=0)
    [(dead_body, reason)] = books.queue.dead_letters()
    assert dead_body == body
    assert re.match(rf"{error}: .*\bday\b", reason)
    assert digest_of(books.ledger) == before
    assert books.ledger.waiting() == {(SALE_CLOSE.window_date, SALE.payment_ref)}
    assert books.calendar.latest() is None


def test_a_close_that_arrives_first_is_processed_after_its_facts() -> None:
    books = Books()

    report = books.drain([FIRST.close, *FIRST.captures, *FIRST.rows])

    assert report == DrainReport(processed=len(FIRST.events()), dead_lettered=0, waiting=0)
    assert set(books.ledger.exceptions()) == FIRST.answer_key


def test_a_close_whose_facts_never_arrive_is_left_waiting() -> None:
    books = Books()

    report = books.drain([FIRST.close, *FIRST.captures])

    assert report == DrainReport(processed=len(FIRST.captures), dead_lettered=0, waiting=1)
    assert books.queue.pending() == 1
    assert books.ledger.entries() == []


def test_two_waiting_closes_do_not_keep_the_worker_running() -> None:
    books = Books()

    report = books.drain([FIRST.close, SECOND.close])

    assert report == DrainReport(processed=0, dead_lettered=0, waiting=2)
    assert books.queue.pending() == 2


def test_waiting_closes_finish_when_their_facts_arrive_later() -> None:
    books = Books()
    books.drain([FIRST.close, SECOND.close])

    report = books.drain([*SECOND.captures, *SECOND.rows, *FIRST.captures, *FIRST.rows])

    assert (report.dead_lettered, report.waiting, books.queue.pending()) == (0, 0, 0)
    assert set(books.ledger.exceptions()) == FIRST.answer_key | SECOND.answer_key


# The last four are permanent when a message is decoded, but a use case that raises one has a bug.
@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, RecursionError])
def test_an_unexpected_error_propagates_and_the_message_is_not_acknowledged(
    error: type[Exception],
) -> None:
    books = Books(BrokenLedger(error("bug")))

    with pytest.raises(error, match="bug"):
        books.drain(FIRST.events())

    assert books.queue.pending() == 1
    assert books.queue.dead_letters() == []


def test_a_message_still_in_flight_does_not_keep_the_worker_running() -> None:
    ledger = BrokenLedger()
    books = Books(ledger)
    with pytest.raises(RuntimeError):
        books.drain(FIRST.events())
    ledger.broken = False

    # The first close was never released, so only the new, incomplete one can be received.
    report = books.drain([SECOND.close])

    assert report == DrainReport(processed=0, dead_lettered=0, waiting=1)


def test_the_hook_runs_before_each_acknowledgement() -> None:
    books = Books()
    books.queue.send(map(to_json, FIRST.captures))
    seen: list[tuple[str, int]] = []

    drain_queue(
        books.queue,
        books.facts,
        books.ledger,
        hook=lambda point: seen.append((point, books.queue.pending())),
    )()

    count = len(FIRST.captures)
    assert seen == [("before_ack", left) for left in range(count, 0, -1)]


def test_one_message_can_be_handled_without_the_loop() -> None:
    facts, ledger = InMemoryFactStore(), InMemoryLedger()
    handle_event = HandleEvent(
        RecordFact(facts),
        RecordNotice(InMemoryNotices()),
        close_window(facts, ledger),
        start_day(ledger),
    )
    capture = to_json(PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30))
    close = to_json(WindowClosed("close", "w1", 1, 0, WINDOW_DATE))

    assert handle_event(close) is False
    assert handle_event(capture) is True
    assert handle_event(close) is True
    assert len(ledger.entries()) == 1
    with pytest.raises(PERMANENT_ERRORS) as unreadable:
        handle_event("not json")
    assert dead_letter_reason(unreadable.value).startswith("JSONDecodeError: ")
    with pytest.raises(PERMANENT_ERRORS) as late:
        handle_event(capture.replace("c1", "c2"))
    assert dead_letter_reason(late.value).startswith("LateFact: ")
