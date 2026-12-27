"""The queue loop, on in-memory ports."""

from collections.abc import Iterable

import pytest

from settleguard.application.codec import to_json
from settleguard.application.ports import PostResult
from settleguard.application.worker import DrainReport, drain
from settleguard.domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.journal import Entry
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import generate
from tests.fakes import InMemoryFactStore, InMemoryLedger, InMemoryQueue, digest_of

FIRST = generate(1, 20, window_id="w1")
SECOND = generate(2, 20, window_id="w2", first_ref=1000)


class Books:
    """A queue, a fact store and a ledger that live as long as each other."""

    def __init__(self, ledger: InMemoryLedger | None = None) -> None:
        self.queue = InMemoryQueue()
        self.facts = InMemoryFactStore()
        self.ledger = ledger or InMemoryLedger()

    def drain(self, events: Iterable[Event] = ()) -> DrainReport:
        self.queue.send(map(to_json, events))
        return drain(self.queue, self.facts, self.ledger)

    def errors(self) -> list[str]:
        return [error.partition(":")[0] for _, error in self.queue.dead_letters()]


class BrokenLedger(InMemoryLedger):
    broken = True

    def post(self, entry: Entry) -> PostResult:
        if self.broken:
            raise RuntimeError("ledger is down")
        return super().post(entry)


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


def test_a_reused_event_id_is_dead_lettered() -> None:
    books = Books()
    capture = FIRST.captures[0]
    other = PaymentCaptured(capture.event_id, "w1", make_ref(9999), 500, "USD", 10)

    assert books.drain([capture, other]).dead_lettered == 1
    assert books.errors() == ["FactConflict"]


def test_an_overflowing_window_is_dead_lettered() -> None:
    books = Books()
    close = WindowClosed("close", "w1", 0, 0)

    assert books.drain([FIRST.captures[0], close]).dead_lettered == 1
    assert books.errors() == ["WindowOverflow"]


def test_a_payment_already_settled_elsewhere_is_dead_lettered() -> None:
    def window(window_id: str) -> list[Event]:
        ref = make_ref(1)
        return [
            PaymentCaptured(f"{window_id}-c", window_id, ref, 1000, "USD", 30),
            SettlementRow(f"{window_id}-r", window_id, ref, 1000, 30, 970, "USD"),
            WindowClosed(f"{window_id}-close", window_id, 1, 1),
        ]

    books = Books()

    report = books.drain(window("w1") + window("w2"))

    assert report == DrainReport(processed=5, dead_lettered=1, waiting=0)
    assert books.errors() == ["PostingConflict"]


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


def test_an_unexpected_error_propagates_and_the_message_is_not_acknowledged() -> None:
    books = Books(BrokenLedger())

    with pytest.raises(RuntimeError):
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

    drain(
        books.queue,
        books.facts,
        books.ledger,
        hook=lambda point: seen.append((point, books.queue.pending())),
    )

    count = len(FIRST.captures)
    assert seen == [("before_ack", left) for left in range(count, 0, -1)]
