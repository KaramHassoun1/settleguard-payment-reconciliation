"""Files that go through the three real handlers give the ledger that `WindowClosingService` gives.
Those of a history, with its day messages, give its answer key.

The queues between the handlers reorder, repeat and redeliver messages. The seed in a test's name
decides every random choice. In memory that repeats a run exactly, while on DynamoDB the handlers
use several threads, whose timing no seed decides.
"""

import random
from collections.abc import Collection, Iterator, Sequence
from datetime import date
from threading import Lock
from typing import NamedTuple, cast

import pytest

from domain.models.events import Event, SettlementRow, WindowClosedEvent
from domain.models.journal_entry import JournalEntry
from domain.models.message import REASON, OutgoingMessage
from domain.models.message_codec import event_to_json
from domain.models.payment_card import ExceptionClosing, PaymentCard, PaymentChange
from domain.models.payment_match import ExceptionReason, ReconciliationException
from domain.models.window_part import split_window
from domain.ports.calendar_port import CalendarPort
from domain.ports.early_row_port import EarlyRowPort
from domain.ports.exception_writer_port import ExceptionWriterPort
from domain.ports.ledger_reader_port import LedgerReaderPort
from domain.ports.payment_card_port import PaymentCardPort
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.sqs.adapters.message_sqs_adapter import MessageSendError
from synthetic.generator import Dataset, generate
from synthetic.history import generate_history
from tests.assembly import AnyFactStore, AnyLedger, build_window_closing_service
from tests.comparing import answer_key_of, check_accounts, result_of
from tests.fakes import (
    WINDOW_DATE,
    CalendarInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    digest_of,
    facts_of,
    is_empty,
    stored,
)
from tests.simulated_aws import MAX_RECEIVES, Clock, Pipeline, Refused, StandardQueue

FACTS_PER_PART = 20
DATA = generate(3, 60)
# Two windows with no payment in common: the references of the first are numbered below 61.
FIRST = generate(4, 30, window_id="w1")
SECOND = generate(5, 30, window_id="w2", first_ref=1000)
# Five windows and their day messages, with payments that are paid late, never or wrongly.
HISTORY = generate_history(9, 60)
HISTORY_FILES = 12
# The longest delay of a waiting close.
LONGEST_WAIT_SECONDS = 900


class Run(NamedTuple):
    """The stores of one run, and what makes the run repeatable."""

    facts: AnyFactStore
    ledger: AnyLedger
    seed: int
    workers: int
    # None for the runs without day messages.
    calendar: CalendarPort | None = None

    def pipeline(self, ledger: AnyLedger | None = None, repeats: float = 0.1) -> Pipeline:
        return Pipeline(
            self.facts,
            ledger or self.ledger,
            self.seed,
            facts_per_part=FACTS_PER_PART,
            workers=self.workers,
            repeats=repeats,
            calendar=self.calendar,
        )


@pytest.fixture
def run(request: pytest.FixtureRequest) -> Run:
    store, seed = request.param
    if store == "memory":
        # One thread, so that a failure can be repeated exactly.
        return Run(
            FactInMemoryAdapter(), LedgerInMemoryAdapter(), seed, 1, CalendarInMemoryAdapter()
        )
    client, table = request.getfixturevalue("client"), request.getfixturevalue("table_name")
    facts, ledger = FactDynamoDbAdapter(client, table), LedgerDynamoDbAdapter(client, table)
    return Run(facts, ledger, seed, 4, CalendarDynamoDbAdapter(client, table))


def runs(memory: int, dynamodb: int = 0) -> pytest.MarkDecorator:
    """Run the test with this many seeds on each kind of store."""
    return pytest.mark.parametrize(
        "run",
        [
            *(pytest.param(("memory", n), id=f"memory-seed{n}") for n in range(memory)),
            *(
                pytest.param(("dynamodb", n), id=f"dynamodb-seed{n}", marks=pytest.mark.db)
                for n in range(dynamodb)
            ),
        ],
        indirect=True,
    )


def jsonl(events: Sequence[Event]) -> bytes:
    return "".join(f"{event_to_json(event)}\n" for event in events).encode()


def upload(pipeline: Pipeline, seed: int, *windows: Dataset, name: str = "day") -> None:
    """Every event of the windows and 25% repeats, shuffled over three files. One is sent twice."""
    rng = random.Random(seed)
    events = [event for window in windows for event in window.events()]
    events += rng.choices(events, k=len(events) // 4)
    rng.shuffle(events)
    files = [(f"inbox/{name} {n}.jsonl", jsonl(events[n::3])) for n in range(3)]
    for file, content in [*files, rng.choice(files)]:
        pipeline.upload(file, content)


def in_order_of_arrival(seed: int) -> list[Event]:
    """Every event of the history, and a quarter as many repeats, roughly as they could arrive.

    A window comes at any time, with its events spread over a stretch. The day messages come nearly
    in the order of their days, and run behind the windows, so that there are days to come when a
    window is posted. In an even shuffle a late day would nearly always come first, and every window
    would then flag its own payments.
    """
    rng = random.Random(seed)
    places: list[tuple[float, Event]] = []
    for window in HISTORY.windows:
        start = rng.random()
        places += [(start + rng.random() / 4, event) for event in window]
    days = HISTORY.days
    places += [(0.5 + (n + 2 * rng.random()) / len(days), day) for n, day in enumerate(days)]
    repeats = rng.choices(places, k=len(places) // 4)
    # A repeat comes after what it repeats.
    places += [(place + rng.random() / 4, event) for place, event in repeats]
    return [event for _, event in sorted(places, key=lambda place: place[0])]


def upload_history(pipeline: Pipeline, seed: int) -> None:
    """Upload the history in files, one after the other. One of them is sent twice."""
    events = in_order_of_arrival(seed)
    size = -(-len(events) // HISTORY_FILES)
    files = [
        (f"inbox/{n}.jsonl", jsonl(events[n * size : (n + 1) * size])) for n in range(HISTORY_FILES)
    ]
    for name, content in [*files, random.Random(seed).choice(files)]:
        pipeline.upload(name, content)
        # Long enough for a close that waits for its facts to be looked at again, so that a window
        # does not wait for the last file.
        pipeline.run(until=pipeline.clock.now + LONGEST_WAIT_SECONDS)


def digest_of_close_window(*windows: Dataset) -> str:
    ledger = LedgerInMemoryAdapter()
    for window in windows:
        assert build_window_closing_service(
            stored(facts_of(window)), ledger, workers=1
        ).close_window(window.close)
    return digest_of(ledger)


def check(run: Run, pipeline: Pipeline, *windows: Dataset) -> None:
    """The ledger is right and complete, and nothing was set aside."""
    assert pipeline.dead_letters() == []
    for window in windows:
        parts = split_window(window.close, FACTS_PER_PART)
        assert len(parts) > 1
        assert run.facts.list_posted_parts(window.close.window_id) == set(parts)
    expected = frozenset[ReconciliationException]().union(
        *(window.answer_key for window in windows)
    )
    assert set(run.ledger.list_open_exceptions()) == expected
    assert digest_of(run.ledger) == digest_of_close_window(*windows)


def reasons(pipeline: Pipeline) -> set[str]:
    """Why messages were set aside. A message that is repeated can be set aside twice."""
    return {message.attributes[REASON] for message in pipeline.dead_letters()}


@runs(memory=10, dynamodb=3)
def test_files_give_the_ledger_of_close_window(run: Run) -> None:
    pipeline = run.pipeline()
    upload(pipeline, run.seed, DATA)

    pipeline.run()

    check(run, pipeline, DATA)


@runs(memory=10, dynamodb=1)
def test_two_interleaved_windows_give_the_ledger_of_close_window(run: Run) -> None:
    pipeline = run.pipeline()
    upload(pipeline, run.seed, FIRST, SECOND)

    pipeline.run()

    check(run, pipeline, FIRST, SECOND)


@runs(memory=10, dynamodb=1)
def test_uploading_a_posted_window_again_changes_nothing(run: Run) -> None:
    pipeline = run.pipeline()
    upload(pipeline, run.seed, DATA)
    pipeline.run()
    digest, parts_sent = digest_of(run.ledger), pipeline.parts.sent
    assert parts_sent > 0

    upload(pipeline, run.seed + 1, DATA, name="the same day")
    pipeline.run()

    assert digest_of(run.ledger) == digest
    assert pipeline.parts.sent == parts_sent
    check(run, pipeline, DATA)


@runs(memory=10, dynamodb=1)
def test_the_files_of_a_history_give_its_answer_key(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    found_overdue: list[str] = []
    list_waiting = run.ledger.list_waiting_payment_refs

    def spy(section: int, until: date) -> Iterator[str]:
        """Only a day message reads the list."""
        for payment_ref in list_waiting(section, until):
            found_overdue.append(payment_ref)
            yield payment_ref

    monkeypatch.setattr(run.ledger, "list_waiting_payment_refs", spy)
    pipeline = run.pipeline()
    upload_history(pipeline, run.seed)

    pipeline.run()

    assert pipeline.dead_letters() == []
    closes = [e for e in HISTORY.events() if isinstance(e, WindowClosedEvent)]
    parts = [split_window(close, FACTS_PER_PART) for close in closes]
    # Some windows are large enough to be posted in several parts.
    assert sum(map(len, parts)) > len(closes)
    for close, of_window in zip(closes, parts, strict=True):
        assert run.facts.list_posted_parts(close.window_id) == set(of_window)
    check_accounts(run.ledger)
    result = result_of(run.ledger, HISTORY.events())
    assert (result.statuses, result.waiting, result.exceptions) == answer_key_of(HISTORY)
    # Else the run would show little: rows came before their sales, and day messages found
    # payments to flag, because not every window came after every day. Checked for the seeds in use.
    # With a few other seeds no day message flags anything, without a fault.
    closed = {closing.exception.reason for closing in run.ledger.list_closed_exceptions()}
    assert ExceptionReason.MISSING_IN_LEDGER in closed
    assert found_overdue


class FailsNowAndThen(PaymentCardPort, EarlyRowPort, ExceptionWriterPort, LedgerReaderPort):
    """A ledger that raises on the given changes of a card, counted over the whole run."""

    def __init__(self, ledger: AnyLedger, failing: Collection[int]) -> None:
        self._ledger = ledger
        self._failing = failing
        self._lock = Lock()
        self.changes = 0

    def get_payment_card(self, payment_ref: str) -> PaymentCard:
        return self._ledger.get_payment_card(payment_ref)

    def apply_payment_change(self, change: PaymentChange) -> bool:
        with self._lock:
            self.changes += 1
            number = self.changes
        if number in self._failing:
            raise RuntimeError(f"change {number} fails")
        return self._ledger.apply_payment_change(change)

    def add_early_rows(self, rows: Sequence[SettlementRow]) -> None:
        self._ledger.add_early_rows(rows)

    def list_early_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        return self._ledger.list_early_rows(payment_ref, window_id)

    def open_exception(self, e: ReconciliationException) -> None:
        self._ledger.open_exception(e)

    def close_exception(self, closing: ExceptionClosing) -> None:
        self._ledger.close_exception(closing)

    def list_entries(self) -> list[JournalEntry]:
        return self._ledger.list_entries()

    def list_payment_statuses(self) -> dict[str, str]:
        return self._ledger.list_payment_statuses()

    def list_payment_cards(self) -> list[PaymentCard]:
        return self._ledger.list_payment_cards()

    def list_waiting_payments(self) -> set[tuple[date, str]]:
        return self._ledger.list_waiting_payments()

    def list_open_exceptions(self) -> list[ReconciliationException]:
        return self._ledger.list_open_exceptions()

    def list_closed_exceptions(self) -> list[ExceptionClosing]:
        return self._ledger.list_closed_exceptions()


@runs(memory=10, dynamodb=1)
def test_a_ledger_that_fails_now_and_then_gives_the_same_ledger(run: Run) -> None:
    # Three failures leave every part under the 5 receives that a queue allows.
    ledger = FailsNowAndThen(run.ledger, failing={5, 40, 90})
    # Neither of the two ledgers itself, but it plays every role of the one it wraps.
    pipeline = run.pipeline(cast(AnyLedger, ledger))
    upload(pipeline, run.seed, DATA)

    pipeline.run()

    assert ledger.changes > 90
    check(run, pipeline, DATA)


@runs(memory=10, dynamodb=1)
def test_sends_that_fail_now_and_then_give_the_same_ledger(run: Run) -> None:
    # Everything once and without repeats, so that nothing makes up for a message that is lost.
    pipeline = run.pipeline(repeats=0)
    facts = facts_of(DATA)
    random.Random(run.seed).shuffle(facts)
    # What fails is the copy of the close, which has to wait for the second file, then the lines of
    # that file, and then the parts. The seed decides how much of each send still goes through.
    pipeline.events.failing_sends = {2, 4}
    pipeline.parts.failing_sends = {1}

    pipeline.upload("inbox/a.jsonl", jsonl([*facts[:60], DATA.close]))
    pipeline.run(until=0)
    assert pipeline.events.failed_sends == 1
    assert [message.body for message in pipeline.events.messages()] == [event_to_json(DATA.close)]
    pipeline.upload("inbox/b.jsonl", jsonl(facts[60:]))
    pipeline.run()

    assert (pipeline.events.failed_sends, pipeline.parts.failed_sends) == (2, 1)
    check(run, pipeline, DATA)


@runs(memory=3)
def test_a_window_that_misses_a_fact_ends_as_a_dead_letter_and_can_be_sent_back(run: Run) -> None:
    # Without repeats, as each copy of a waiting close would wait and be repeated by itself.
    pipeline = run.pipeline(repeats=0)
    missing = random.Random(run.seed).choice(facts_of(DATA))
    pipeline.upload("inbox/a.jsonl", jsonl([event for event in DATA.events() if event != missing]))

    pipeline.run()

    [letter] = pipeline.dead_letters()
    assert letter.body == event_to_json(DATA.close)
    assert letter.attributes[REASON].startswith("still waiting for facts")
    assert 23.9 < pipeline.clock.now / 3600 < 24.1
    assert isinstance(run.ledger, LedgerInMemoryAdapter)
    assert is_empty(run.ledger)

    pipeline.upload("inbox/b.jsonl", jsonl([missing]))
    pipeline.run()
    pipeline.events_dead_letters.move_to(pipeline.events)
    pipeline.run()

    check(run, pipeline, DATA)


@runs(memory=10)
def test_a_bad_line_does_not_stop_its_file(run: Run) -> None:
    pipeline = run.pipeline()
    lines = jsonl(DATA.events()).splitlines(keepends=True)
    # The first cannot be sent at all, and the second is not an event.
    lines[10:10] = [b'{"type": "\xff"}\n', b'{"type": "refund"}\n']
    pipeline.upload("inbox/a.jsonl", b"".join(lines))

    pipeline.run()

    assert reasons(pipeline) == {"not valid UTF-8", "ValueError: unknown event type: 'refund'"}
    assert {
        (message.attributes["file"], message.attributes["line"])
        for message in pipeline.dead_letters()
        if "file" in message.attributes
    } == {("inbox/a.jsonl", "11")}
    assert digest_of(run.ledger) == digest_of_close_window(DATA)


@runs(memory=10)
def test_a_second_close_with_other_counts_is_a_dead_letter(run: Run) -> None:
    pipeline = run.pipeline()
    upload(pipeline, run.seed, DATA)
    pipeline.run()
    check(run, pipeline, DATA)
    captures, rows = DATA.close.expected_counts

    pipeline.upload(
        "inbox/late.jsonl",
        jsonl([WindowClosedEvent("second", "w1", captures + 1, rows, WINDOW_DATE)]),
    )
    pipeline.run()

    [reason] = reasons(pipeline)
    assert reason.startswith("FactConflictError: ")
    assert digest_of(run.ledger) == digest_of_close_window(DATA)


# The imitation


def test_a_seed_always_gives_the_same_run() -> None:
    def posted(seed: int) -> list[JournalEntry]:
        """The entries in the order in which they were posted."""
        run = Run(FactInMemoryAdapter(), LedgerInMemoryAdapter(), seed, workers=1)
        pipeline = run.pipeline()
        upload(pipeline, 0, DATA)
        pipeline.run()
        return run.ledger.list_entries()

    assert posted(1) == posted(1)
    assert posted(1) != posted(2)


def new_queue(
    dead_letters: StandardQueue | None = None, repeats: float = 0.0, seed: int = 0
) -> StandardQueue:
    return StandardQueue("queue", Clock(), random.Random(seed), dead_letters, repeats)


@pytest.mark.parametrize(
    "message",
    [
        pytest.param(OutgoingMessage("\x00"), id="NUL"),
        pytest.param(OutgoingMessage("\x1f"), id="last control character"),
        pytest.param(OutgoingMessage("\ufffe"), id="not a character"),
        pytest.param(OutgoingMessage("\ud800"), id="half a surrogate pair"),
        pytest.param(OutgoingMessage(""), id="empty body"),
        pytest.param(OutgoingMessage("a" * 1_048_577), id="body too long"),
        pytest.param(OutgoingMessage("é" * 524_289), id="body too long in bytes"),
        pytest.param(
            OutgoingMessage("a" * 1_048_564, attributes={"waits": "10"}), id="too long together"
        ),
        pytest.param(OutgoingMessage("a", attributes={"reason": "\x0b"}), id="bad attribute"),
        pytest.param(OutgoingMessage("a", attributes={"reason": ""}), id="empty attribute"),
        pytest.param(
            OutgoingMessage("a", attributes={f"a{n}": "b" for n in range(11)}),
            id="eleven attributes",
        ),
        pytest.param(OutgoingMessage("a", delay_seconds=901), id="delay too long"),
        pytest.param(OutgoingMessage("a", delay_seconds=-1), id="negative delay"),
    ],
)
def test_the_imitated_queue_refuses_what_sqs_refuses(message: OutgoingMessage) -> None:
    queue = new_queue()

    with pytest.raises(Refused):
        queue.send_messages([message])

    assert len(queue) == queue.sent == 0


def test_the_imitated_queue_takes_what_is_just_within_the_limits() -> None:
    messages = [
        OutgoingMessage("\t\n\r ~\x7f\ud7ff\ue000\ufffd\U00010000\U0010ffff", delay_seconds=900),
        OutgoingMessage("a" * 1_048_576),
        # 5 for the name, 6 for the type and 2 for the value.
        OutgoingMessage("a" * 1_048_563, attributes={"waits": "10"}),
    ]
    queue = new_queue()

    queue.send_messages(messages)

    assert [message.body for message in queue.messages()] == [m.body for m in messages]


def test_the_imitated_queue_reorders_and_repeats_what_was_handled() -> None:
    queue = new_queue(repeats=0.5)
    queue.send_messages(OutgoingMessage(str(number)) for number in range(100))

    received: list[int] = []
    while len(queue):
        batch = queue.receive(10)
        received += [int(message.body) for message in batch]
        queue.settle(batch, failed=())

    assert set(received) == set(range(100))
    assert received[:100] != sorted(received[:100])
    assert 120 < len(received) < 180
    assert max(map(received.count, received)) == 2


def test_a_message_that_keeps_failing_moves_to_the_dead_letters_of_the_imitated_queue() -> None:
    dead_letters = new_queue()
    queue = new_queue(dead_letters)
    message = OutgoingMessage("a", attributes={"waits": "3"})
    queue.send_messages([message])

    for receives in range(1, MAX_RECEIVES + 1):
        assert len(dead_letters) == 0
        [received] = queue.receive(10)
        assert received.receives == receives
        queue.settle([received], failed=[received.id])

    assert len(queue) == 0
    assert dead_letters.messages() == [message]


def test_a_failing_send_to_the_imitated_queue_loses_at_least_one_message() -> None:
    messages = [OutgoingMessage(str(number)) for number in range(5)]
    accepted = set()
    for seed in range(50):
        queue = new_queue(seed=seed)
        queue.failing_sends = {2}
        queue.send_messages(messages)
        queue.send_messages([])
        with pytest.raises(MessageSendError):
            queue.send_messages(messages)
        accepted.add(len(queue) - 5)
        queue.send_messages(messages)
        assert queue.failed_sends == 1

    assert accepted == {0, 1, 2, 3, 4}


def test_a_delayed_message_cannot_be_received_early() -> None:
    clock = Clock()
    queue = StandardQueue("queue", clock, random.Random(0))
    queue.send_messages([OutgoingMessage("a", delay_seconds=30)])

    clock.now = 29
    assert queue.receive(10) == []
    assert queue.next_visible_at() == 30
    clock.now = 30
    assert [message.body for message in queue.receive(10)] == ["a"]
