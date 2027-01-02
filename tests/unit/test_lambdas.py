"""The handlers behind the functions that Lambda calls, on in-memory ports."""

import json
import logging
from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from threading import Barrier, Event, Lock

import pytest

from adapters.sqs.message_sqs_adapter import MessageSendError
from domain.models.events import (
    DayStartedEvent,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.fact import Fact, FactAddResult
from domain.models.message import OutgoingMessage
from domain.models.message_codec import event_to_json, part_to_json
from domain.models.payment_card import PaymentChange
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import SECTIONS
from domain.models.window_part import WindowPart
from domain.services.event_delivery_service import WAITS, calculate_wait_seconds
from domain.services.file_splitting_service import FileSplittingService
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord
from entrypoints.lambdas.post_parts.post_parts import handle_parts
from entrypoints.lambdas.record_events.record_events import handle_events
from entrypoints.lambdas.split_files.split_files import handle_files
from tests.assembly import (
    build_day_start_service,
    build_event_delivery_service,
    build_fact_posting_service,
    build_window_part_delivery_service,
)
from tests.fakes import (
    WINDOW_DATE,
    CalendarInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    MessageInMemoryAdapter,
    open_result,
    stored,
)
from tests.simulated_aws import (
    S3_TEST_MESSAGE,
    FileInMemoryAdapter,
    Pipeline,
    notification,
    sqs_record,
)

CAPTURES = [
    PaymentCapturedEvent(f"c{n}", "w1", make_ref(n + 1), 1000, "USD", 30) for n in range(10)
]
CLOSE = WindowClosedEvent("close", "w1", len(CAPTURES), 0, WINDOW_DATE)
PART = WindowPart("w1", 0, 1)


class Unreachable(FactInMemoryAdapter):
    """Fails for one event, for a reason that may pass."""

    def __init__(self, event_id: str) -> None:
        super().__init__()
        self._event_id = event_id

    def add_fact(self, fact: Fact) -> FactAddResult:
        if fact.event_id == self._event_id:
            raise ConnectionError("no answer from the table")
        return super().add_fact(fact)


class FailingSender(MessageInMemoryAdapter):
    """Raises as MessageSqsAdapter does when SQS keeps refusing messages. Sending nothing works."""

    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        if list(messages):
            raise MessageSendError("1 messages were not sent in 5 attempts: InternalError")


class Function:
    """Calls the handlers, and keeps the ports they work on."""

    def __init__(self, facts: FactInMemoryAdapter | None = None) -> None:
        self.files = FileInMemoryAdapter()
        self.facts = facts or FactInMemoryAdapter()
        self.ledger = LedgerInMemoryAdapter()
        self.events = MessageInMemoryAdapter()
        self.parts = MessageInMemoryAdapter()
        self.dead_letters = MessageInMemoryAdapter()
        self.calendar = CalendarInMemoryAdapter()

    def split(self, *bodies: str) -> BatchResponse:
        file_splitting_service = FileSplittingService(self.files, self.events, self.dead_letters)
        return handle_files(event(bodies), file_splitting_service)

    def record(self, *records: SqsRecord) -> BatchResponse:
        event_delivery_service = build_event_delivery_service(
            self.facts, self.events, self.parts, self.dead_letters, calendar=self.calendar
        )
        return handle_events({"Records": list(records)}, event_delivery_service)

    def post(self, *bodies: str) -> BatchResponse:
        window_part_delivery_service = build_window_part_delivery_service(
            self.facts, self.ledger, self.dead_letters, calendar=self.calendar
        )
        return handle_parts(event(bodies), window_part_delivery_service)


def records(bodies: Iterable[str]) -> list[SqsRecord]:
    """One message for each body, with the IDs m0, m1 and so on."""
    return [sqs_record(f"m{number}", body) for number, body in enumerate(bodies)]


def event(bodies: Iterable[str]) -> SqsEvent:
    return {"Records": records(bodies)}


def failed(*message_ids: str) -> BatchResponse:
    return {"batchItemFailures": [{"itemIdentifier": message_id} for message_id in message_ids]}


# Events


def test_only_the_failed_message_of_a_batch_is_reported() -> None:
    function = Function(Unreachable("c3"))

    response = function.record(*records(map(event_to_json, CAPTURES)))

    assert response == failed("m3")
    assert set(function.facts.list_facts_for_window("w1")[0]) == {
        c for c in CAPTURES if c.event_id != "c3"
    }
    assert function.dead_letters.messages == []


def test_a_waiting_close_is_acknowledged() -> None:
    function = Function()

    assert function.record(sqs_record("m0", event_to_json(CLOSE))) == failed()

    assert function.events.messages == [OutgoingMessage(event_to_json(CLOSE), 30, {WAITS: "1"})]
    assert function.parts.messages == function.dead_letters.messages == []


def test_the_count_of_waits_is_read_from_the_message() -> None:
    function = Function()

    # Received 3 times, which is a count of errors and not of waits.
    function.record(sqs_record("m0", event_to_json(CLOSE), {WAITS: "7"}, receives=3))

    assert function.events.messages == [
        OutgoingMessage(event_to_json(CLOSE), calculate_wait_seconds(7), {WAITS: "8"})
    ]


def test_a_count_of_waits_that_is_not_a_number_fails_its_message_only() -> None:
    function = Function()
    unreadable = sqs_record("m0", event_to_json(CLOSE), {WAITS: "many"})

    assert function.record(unreadable, sqs_record("m1", event_to_json(CAPTURES[0]))) == failed("m0")

    assert function.facts.get_fact_counts("w1") == (1, 0)


def test_a_close_with_its_facts_sends_its_parts() -> None:
    function = Function(stored(CAPTURES))

    assert function.record(sqs_record("m0", event_to_json(CLOSE))) == failed()

    assert function.parts.messages == [OutgoingMessage(part_to_json(PART))]
    assert function.events.messages == function.dead_letters.messages == []


def test_an_event_that_can_never_work_is_a_dead_letter_and_acknowledged() -> None:
    function = Function()

    assert function.record(sqs_record("m0", "not json")) == failed()

    assert [message.body for message in function.dead_letters.messages] == ["not json"]


class Meeting(FactInMemoryAdapter):
    """Every fact waits until four are being added, and then a moment for a fifth."""

    def __init__(self) -> None:
        super().__init__()
        self.most = 0
        self._adding = 0
        self._counting = Lock()
        self._four, self._fifth = Barrier(4), Event()

    def add_fact(self, fact: Fact) -> FactAddResult:
        with self._counting:
            self._adding += 1
            self.most = max(self.most, self._adding)
            if self._adding > 4:
                self._fifth.set()
        self._four.wait(timeout=5)
        self._fifth.wait(timeout=0.1)
        with self._counting:
            self._adding -= 1
        return super().add_fact(fact)


def test_four_events_are_recorded_at_the_same_time_and_no_more() -> None:
    facts = Meeting()

    assert Function(facts).record(*records(map(event_to_json, CAPTURES[:8]))) == failed()

    assert facts.most == 4
    assert facts.get_fact_counts("w1") == (8, 0)


# Files


def test_every_file_that_a_message_names_is_split() -> None:
    function = Function()
    function.files.put("inbox/a b.jsonl", b"{a}\n{b}\n")
    function.files.put("inbox/c.jsonl", b"{c}\n{\x00}\n")

    assert function.split(notification("inbox/a b.jsonl", "inbox/c.jsonl")) == failed()

    assert [message.body for message in function.events.messages] == ["{a}", "{b}", "{c}"]
    [letter] = function.dead_letters.messages
    assert (letter.attributes["file"], letter.attributes["line"]) == ("inbox/c.jsonl", "2")


def test_a_file_that_fails_after_another_brings_the_message_back() -> None:
    function = Function()
    function.files.put("inbox/a.jsonl", b"{a}\n")
    body = notification("inbox/a.jsonl", "inbox/b.jsonl")

    assert function.split(body) == failed("m0")
    function.files.put("inbox/b.jsonl", b"{b}\n")
    assert function.split(body) == failed()

    assert [message.body for message in function.events.messages] == ["{a}", "{a}", "{b}"]


def test_the_test_message_of_s3_is_acknowledged() -> None:
    function = Function()

    assert function.split(S3_TEST_MESSAGE) == failed()

    assert function.events.messages == function.dead_letters.messages == []


def test_a_message_that_is_not_a_notification_is_reported() -> None:
    assert Function().split("{}") == failed("m0")


# Parts


def test_a_part_is_posted_and_acknowledged() -> None:
    function = Function(stored(CAPTURES))
    function.facts.mark_window_closed(CLOSE)

    assert function.post(part_to_json(PART)) == failed()

    assert len(function.ledger.list_entries()) == len(CAPTURES)
    assert function.facts.list_posted_parts("w1") == {PART}


def test_a_part_that_cannot_be_posted_yet_is_reported() -> None:
    function = Function(stored(CAPTURES))

    # The window is not closed.
    assert function.post(part_to_json(PART), "not json") == failed("m0")

    assert [message.body for message in function.dead_letters.messages] == ["not json"]


def test_a_part_whose_ledger_fails_is_reported() -> None:
    class Failing(LedgerInMemoryAdapter):
        def apply_payment_change(self, change: PaymentChange) -> bool:
            raise ConnectionError("no answer from the table")

    function = Function(stored(CAPTURES))
    function.facts.mark_window_closed(CLOSE)
    function.ledger = Failing()

    assert function.post(part_to_json(PART)) == failed("m0")

    assert function.facts.list_posted_parts("w1") == set()


# Days


def test_a_day_through_both_functions_flags_what_starting_it_in_one_go_flags() -> None:
    day = DayStartedEvent(date(2027, 1, 8))
    # One payment of the window of 1 January is paid, the others are not. That of 2 January is not
    # overdue yet.
    paid = SettlementRow("r0", "w1", CAPTURES[0].payment_ref, 1000, 30, 970, "USD")
    young = replace(CAPTURES[0], event_id="y", window_id="w2", payment_ref=make_ref(100))
    function, in_one_go, calendar = Function(), LedgerInMemoryAdapter(), CalendarInMemoryAdapter()
    for ledger in (function.ledger, in_one_go):
        build_fact_posting_service(ledger).post_facts(CAPTURES, [paid], WINDOW_DATE)
        build_fact_posting_service(ledger).post_facts([young], [], date(2027, 1, 2))
    build_day_start_service(in_one_go, calendar).start_day(day)

    assert function.record(sqs_record("m0", event_to_json(day))) == failed()
    assert function.post(*(message.body for message in function.parts.messages)) == failed()

    assert len(function.parts.messages) == SECTIONS
    assert len(function.ledger.list_open_exceptions()) == len(CAPTURES) - 1
    assert open_result(function.ledger) == open_result(in_one_go)
    assert function.dead_letters.messages == []


def test_a_day_comes_back_if_its_sections_cannot_be_sent() -> None:
    function = Function()
    function.parts = FailingSender()

    assert function.record(
        sqs_record("m0", event_to_json(DayStartedEvent(date(2027, 1, 8))))
    ) == failed("m0")

    assert function.calendar.find_latest_day() == date(2027, 1, 8)


def test_the_functions_of_a_pipeline_see_the_same_days() -> None:
    facts, ledger = FactInMemoryAdapter(), LedgerInMemoryAdapter()
    pipeline = Pipeline(facts, ledger, seed=1)
    pipeline.events.send_messages(
        [OutgoingMessage(event_to_json(DayStartedEvent(date(2027, 1, 8))))]
    )
    pipeline.run()

    # A window that is posted after the day is overdue already.
    lines = [*map(event_to_json, CAPTURES), event_to_json(CLOSE)]
    pipeline.upload("inbox/a.jsonl", "\n".join(lines).encode())
    pipeline.run()

    assert len(ledger.list_open_exceptions()) == len(CAPTURES)
    assert ledger.list_waiting_payments() == set()
    assert pipeline.dead_letters() == []


# A message whose replacement cannot be sent has to come back, or what it asks for is lost.


def test_a_waiting_close_comes_back_if_its_copy_cannot_be_sent() -> None:
    function = Function()
    function.events = FailingSender()

    assert function.record(*records([event_to_json(CLOSE), event_to_json(CAPTURES[0])])) == failed(
        "m0"
    )


def test_a_close_comes_back_if_its_parts_cannot_be_sent() -> None:
    function = Function(stored(CAPTURES))
    function.parts = FailingSender()
    close = sqs_record("m0", event_to_json(CLOSE))

    assert function.record(close) == failed("m0")

    # The window is closed by now, and the parts are still sent.
    function.parts = MessageInMemoryAdapter()
    assert function.record(close) == failed()
    assert function.parts.messages == [OutgoingMessage(part_to_json(PART))]


def test_a_bad_event_comes_back_if_it_cannot_be_set_aside() -> None:
    function = Function()
    function.dead_letters = FailingSender()

    assert function.record(*records(["not json", event_to_json(CAPTURES[0])])) == failed("m0")


def test_a_bad_part_comes_back_if_it_cannot_be_set_aside() -> None:
    function = Function()
    function.dead_letters = FailingSender()

    assert function.post("not json") == failed("m0")


@pytest.mark.parametrize("queue", ["events", "dead_letters"])
def test_a_file_comes_back_if_its_lines_cannot_be_sent(queue: str) -> None:
    function = Function()
    setattr(function, queue, FailingSender())
    function.files.put("inbox/a.jsonl", b"{a}\n{\x00}\n")

    assert function.split(notification("inbox/a.jsonl")) == failed("m0")


# The log


def counts(caplog: pytest.LogCaptureFixture) -> dict[str, int]:
    """What the one line at INFO says."""
    [line] = [record.getMessage() for record in caplog.records if record.levelname == "INFO"]
    assert "\n" not in line
    found: dict[str, int] = json.loads(line)
    return found


def test_a_call_logs_one_line_that_counts_the_outcomes(caplog: pytest.LogCaptureFixture) -> None:
    # As in Lambda, where only the logger itself can let a line below WARNING through.
    assert logging.getLogger().level == logging.WARNING
    function = Function(Unreachable("c1"))

    function.record(*records([*map(event_to_json, CAPTURES[:4]), "not json", event_to_json(CLOSE)]))

    assert counts(caplog) == {"done": 3, "waiting": 1, "dead_lettered": 1, "failed": 1}


def test_a_call_that_splits_files_logs_how_many_lines(caplog: pytest.LogCaptureFixture) -> None:
    function = Function()
    function.files.put("inbox/a.jsonl", b"{a}\n{b}\n{\x00}\n")

    function.split(notification("inbox/a.jsonl"), notification("inbox/missing.jsonl"))

    assert counts(caplog) == {"files": 1, "sent": 2, "refused": 1, "failed": 1}


def test_a_call_that_posts_a_part_logs_its_outcome(caplog: pytest.LogCaptureFixture) -> None:
    Function().post("not json")

    assert counts(caplog) == {"done": 0, "waiting": 0, "dead_lettered": 1, "failed": 0}


def test_a_log_line_does_not_hold_the_body(caplog: pytest.LogCaptureFixture) -> None:
    function = Function(Unreachable("c3"))

    function.record(*records(map(event_to_json, CAPTURES)))
    function.split('{"account": "4000-1234"}')

    # The message ID and the traceback are there to find out what happened.
    assert "message m3 failed" in caplog.text
    assert "Traceback" in caplog.text
    assert "ConnectionError: no answer from the table" in caplog.text
    assert "message m0 failed" in caplog.text
    assert not [c for c in CAPTURES if c.payment_ref in caplog.text]
    assert "4000-1234" not in caplog.text
