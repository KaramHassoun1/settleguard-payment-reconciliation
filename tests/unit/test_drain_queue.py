"""The queue loop, on in-memory ports."""

import json
import re
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from domain.models.events import (
    MAX_AMOUNT_MINOR,
    MAX_ID_BYTES,
    DayStartedEvent,
    Event,
    Evidence,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.message_codec import event_to_json
from domain.models.payment_card import PaymentChange
from domain.models.payment_match import (
    ExceptionReason,
    ReconciliationException,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.services.event_handling_service import EventHandlingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.queue_draining_service import QueueDrainReport
from domain.services.shared.deliveries import PERMANENT_ERRORS, describe_dead_letter
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from synthetic.generator import generate
from tests.assembly import (
    build_day_start_service,
    build_queue_draining_service,
    build_window_closing_service,
)
from tests.fakes import (
    WINDOW_DATE,
    CalendarInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    MessageQueueInMemoryAdapter,
    NoticeInMemoryAdapter,
    RefusingLedger,
    digest_of,
)

FIRST = generate(1, 20, window_id="w1")
SECOND = generate(2, 20, window_id="w2", first_ref=1000)


class Books:
    """A queue, a fact store, a ledger and a calendar that live as long as each other."""

    def __init__(self, ledger: LedgerInMemoryAdapter | None = None) -> None:
        self.queue = MessageQueueInMemoryAdapter()
        self.facts = FactInMemoryAdapter()
        self.ledger = ledger or LedgerInMemoryAdapter()
        self.calendar = CalendarInMemoryAdapter()

    def drain(self, events: Iterable[Event] = ()) -> QueueDrainReport:
        self.queue.send(map(event_to_json, events))
        return build_queue_draining_service(
            self.queue, self.facts, self.ledger, calendar=self.calendar
        ).drain_queue()

    def errors(self) -> list[str]:
        return [error.partition(":")[0] for _, error in self.queue.dead_letters()]


class BrokenLedger(LedgerInMemoryAdapter):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.broken = True
        self._error = error or RuntimeError("ledger is down")

    def apply_payment_change(self, change: PaymentChange) -> bool:
        if self.broken:
            raise self._error
        return super().apply_payment_change(change)


def test_a_complete_window_is_processed() -> None:
    books = Books()

    report = books.drain(FIRST.events())

    assert report == QueueDrainReport(processed=len(FIRST.events()), dead_lettered=0, waiting=0)
    assert set(books.ledger.list_open_exceptions()) == FIRST.answer_key
    assert books.queue.pending() == 0


def test_a_late_fact_is_dead_lettered_and_changes_nothing() -> None:
    books = Books()
    books.drain(FIRST.events())
    before = digest_of(books.ledger)
    late = PaymentCapturedEvent("late", "w1", make_ref(9999), 500, "USD", 10)

    report = books.drain([late])

    assert report == QueueDrainReport(processed=0, dead_lettered=1, waiting=0)
    assert books.errors() == ["FactTooLateError"]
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

    assert report == QueueDrainReport(processed=len(FIRST.events()), dead_lettered=1, waiting=0)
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
    ledger = LedgerInMemoryAdapter()
    with closing(MessageSqliteAdapter(tmp_path / "queue.db")) as queue:
        queue.send([body, *map(event_to_json, FIRST.events())])

        report = build_queue_draining_service(queue, FactInMemoryAdapter(), ledger).drain_queue()

        assert report == QueueDrainReport(processed=len(FIRST.events()), dead_lettered=1, waiting=0)
        [(dead_body, reason)] = queue.dead_letters()
    assert dead_body == body
    assert reason.startswith(f"{error}: ")
    assert set(ledger.list_open_exceptions()) == FIRST.answer_key


def test_a_reused_event_id_is_dead_lettered() -> None:
    books = Books()
    capture = FIRST.captures[0]
    other = PaymentCapturedEvent(capture.event_id, "w1", make_ref(9999), 500, "USD", 10)

    assert books.drain([capture, other]).dead_lettered == 1
    assert books.errors() == ["FactConflictError"]


def test_an_overflowing_window_is_dead_lettered() -> None:
    books = Books()
    close = WindowClosedEvent("close", "w1", 0, 0, WINDOW_DATE)

    assert books.drain([FIRST.captures[0], close]).dead_lettered == 1
    assert books.errors() == ["WindowOverflowError"]


def test_a_payment_already_settled_elsewhere_is_reported_and_not_dead_lettered() -> None:
    def window(window_id: str) -> list[Event]:
        ref = make_ref(1)
        return [
            PaymentCapturedEvent(f"{window_id}-c", window_id, ref, 1000, "USD", 30),
            SettlementRow(f"{window_id}-r", window_id, ref, 1000, 30, 970, "USD"),
            WindowClosedEvent(f"{window_id}-close", window_id, 1, 1, WINDOW_DATE),
        ]

    books = Books()

    report = books.drain(window("w1") + window("w2"))

    assert report == QueueDrainReport(processed=6, dead_lettered=0, waiting=0)
    captures = (Evidence("w1", "w1-c"), Evidence("w2", "w2-c"))
    rows = (Evidence("w1", "w1-r"), Evidence("w2", "w2-r"))
    assert set(books.ledger.list_open_exceptions()) == {
        ReconciliationException("w2", ExceptionReason.DUPLICATE_CAPTURE, captures),
        ReconciliationException("w2", ExceptionReason.DUPLICATE_ROW, rows),
    }


def test_a_window_that_contradicts_the_ledger_is_dead_lettered() -> None:
    books = Books(RefusingLedger(FIRST.captures[0].payment_ref))

    report = books.drain(FIRST.events())

    assert report == QueueDrainReport(len(FIRST.events()) - 1, dead_lettered=1, waiting=0)
    assert books.errors() == ["PostingConflictError"]


SALE = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
SALE_CLOSE = WindowClosedEvent("close", "w1", 1, 0, date(2027, 1, 1))


@pytest.mark.parametrize("window_first", [True, False])
def test_a_day_flags_a_payment_in_the_same_queue(window_first: bool) -> None:
    window: list[Event] = [SALE, SALE_CLOSE]
    day = DayStartedEvent(date(2027, 1, 8))
    books = Books()

    report = books.drain([*window, day] if window_first else [day, *window])

    assert report == QueueDrainReport(processed=3, dead_lettered=0, waiting=0)
    assert books.ledger.list_open_exceptions() == [build_missing_in_settlement_exception(SALE)]
    assert books.ledger.list_waiting_payments() == set()
    assert books.calendar.find_latest_day() == day.day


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

    assert report == QueueDrainReport(processed=0, dead_lettered=1, waiting=0)
    [(dead_body, reason)] = books.queue.dead_letters()
    assert dead_body == body
    assert re.match(rf"{error}: .*\bday\b", reason)
    assert digest_of(books.ledger) == before
    assert books.ledger.list_waiting_payments() == {(SALE_CLOSE.window_date, SALE.payment_ref)}
    assert books.calendar.find_latest_day() is None


def test_a_close_that_arrives_first_is_processed_after_its_facts() -> None:
    books = Books()

    report = books.drain([FIRST.close, *FIRST.captures, *FIRST.rows])

    assert report == QueueDrainReport(processed=len(FIRST.events()), dead_lettered=0, waiting=0)
    assert set(books.ledger.list_open_exceptions()) == FIRST.answer_key


def test_a_close_whose_facts_never_arrive_is_left_waiting() -> None:
    books = Books()

    report = books.drain([FIRST.close, *FIRST.captures])

    assert report == QueueDrainReport(processed=len(FIRST.captures), dead_lettered=0, waiting=1)
    assert books.queue.pending() == 1
    assert books.ledger.list_entries() == []


def test_two_waiting_closes_do_not_keep_the_worker_running() -> None:
    books = Books()

    report = books.drain([FIRST.close, SECOND.close])

    assert report == QueueDrainReport(processed=0, dead_lettered=0, waiting=2)
    assert books.queue.pending() == 2


def test_waiting_closes_finish_when_their_facts_arrive_later() -> None:
    books = Books()
    books.drain([FIRST.close, SECOND.close])

    report = books.drain([*SECOND.captures, *SECOND.rows, *FIRST.captures, *FIRST.rows])

    assert (report.dead_lettered, report.waiting, books.queue.pending()) == (0, 0, 0)
    assert set(books.ledger.list_open_exceptions()) == FIRST.answer_key | SECOND.answer_key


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

    assert report == QueueDrainReport(processed=0, dead_lettered=0, waiting=1)


def test_the_hook_runs_before_each_acknowledgement() -> None:
    books = Books()
    books.queue.send(map(event_to_json, FIRST.captures))
    seen: list[tuple[str, int]] = []

    build_queue_draining_service(
        books.queue,
        books.facts,
        books.ledger,
        hook=lambda point: seen.append((point, books.queue.pending())),
    ).drain_queue()

    count = len(FIRST.captures)
    assert seen == [("before_ack", left) for left in range(count, 0, -1)]


def test_one_message_can_be_handled_without_the_loop() -> None:
    facts, ledger = FactInMemoryAdapter(), LedgerInMemoryAdapter()
    event_handling_service = EventHandlingService(
        FactRecordingService(facts),
        NoticeRecordingService(NoticeInMemoryAdapter()),
        build_window_closing_service(facts, ledger).close_window,
        build_day_start_service(ledger).start_day,
    )
    capture = event_to_json(PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30))
    close = event_to_json(WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE))

    assert event_handling_service.handle_event(close) is False
    assert event_handling_service.handle_event(capture) is True
    assert event_handling_service.handle_event(close) is True
    assert len(ledger.list_entries()) == 1
    with pytest.raises(PERMANENT_ERRORS) as unreadable:
        event_handling_service.handle_event("not json")
    assert describe_dead_letter(unreadable.value).startswith("JSONDecodeError: ")
    with pytest.raises(PERMANENT_ERRORS) as late:
        event_handling_service.handle_event(capture.replace("c1", "c2"))
    assert describe_dead_letter(late.value).startswith("FactTooLateError: ")
