"""Failures that only the DynamoDB ledger can meet, injected around the real client."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from adapters.dynamodb.client import make_client
from adapters.dynamodb.ledger import DynamoLedger
from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.journal import capture_entry
from domain.matching import Match, ReasonCode, ReconException, missing_in_settlement
from domain.payments import (
    Card,
    Change,
    Closing,
    capture_payment,
    flag_overdue,
    note_window,
    settle,
)
from domain.refs import make_ref
from tests.assembly import post_facts
from tests.contention import ContendedClient
from tests.fakes import contents, digest_of
from tests.faults import FaultyClient, cancelled, client_error

pytestmark = pytest.mark.db

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)
C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
LATE = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")
# Three writes: the entry, the card and the line on the waiting list.
CAPTURED = capture_payment(Card(REF), C1, JAN_1, has_rows=False)

LOST_RESPONSE = ReadTimeoutError(endpoint_url="http://127.0.0.1:18000")
WRITES = {"PutItem", "TransactWriteItems"}


def ledger_on(faulty: FaultyClient, table: str, sleeps: list[float]) -> DynamoLedger:
    return DynamoLedger(cast(DynamoDBClient, faulty), table, sleep=sleeps.append)


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(cancelled("TransactionConflict", "None"), id="card"),
        pytest.param(cancelled("None", "TransactionConflict"), id="entry"),
        pytest.param(client_error("TransactionInProgressException"), id="in progress"),
        pytest.param(cancelled("ThrottlingError", "None"), id="throttled"),
        pytest.param(cancelled("None", "ProvisionedThroughputExceeded"), id="over capacity"),
    ],
)
def test_contention_is_retried_with_growing_delays(
    client: DynamoDBClient, table_name: str, fault: ClientError
) -> None:
    sleeps: list[float] = []
    ledger = ledger_on(FaultyClient(client, [fault] * 2), table_name, sleeps)
    assert ledger.apply(CAPTURED) is True
    assert ledger.entries() == [CAPTURED.entry]
    assert len(sleeps) == 2
    assert 0.02 <= sleeps[0] <= 0.04 <= sleeps[1] <= 0.08


def test_contention_that_never_ends_is_raised_after_twelve_attempts(
    client: DynamoDBClient, table_name: str
) -> None:
    fault = cancelled("TransactionConflict", "None")
    faulty, sleeps = FaultyClient(client, [fault] * 100), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)
    with pytest.raises(ClientError) as raised:
        ledger.apply(CAPTURED)
    assert raised.value is fault
    assert (faulty.calls, len(sleeps)) == (12, 11)
    assert ledger.entries() == []
    # The delays double up to 1.28 s, and each is then made up to twice as long.
    shortest = [0.02, 0.04, 0.08, 0.16, 0.32, 0.64, *[1.28] * 5]
    for delay, least in zip(sleeps, shortest, strict=True):
        assert least <= delay <= 2 * least
    # Also the longest ones differ, so that competing writers do not meet again.
    assert len(set(sleeps)) == len(sleeps)


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(cancelled("ValidationError", "None"), id="other reason"),
        pytest.param(
            cancelled("ValidationError", "ConditionalCheckFailed"), id="card state unknown"
        ),
        pytest.param(client_error("ResourceNotFoundException"), id="other error"),
    ],
)
def test_other_failures_are_raised_at_once(
    client: DynamoDBClient, table_name: str, fault: ClientError
) -> None:
    faulty = FaultyClient(client, [fault])
    with pytest.raises(ClientError) as raised:
        ledger_on(faulty, table_name, []).apply(CAPTURED)
    assert raised.value is fault
    assert faulty.calls == 1


type Read = tuple[str, bool, int | None]


def client_that_records(reads: list[Read]) -> DynamoDBClient:
    """A client that adds the name of each read, whether it is consistent, and its limit."""

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name not in WRITES:
            reads.append((model.name, params.get("ConsistentRead", False), params.get("Limit")))

    client = make_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    return client


def test_every_read_is_strongly_consistent_and_limits_its_pages(table_name: str) -> None:
    # DynamoDB Local always returns the latest data, so the requests are checked instead.
    reads: list[Read] = []
    ledger = DynamoLedger(client_that_records(reads), table_name)
    ledger.apply(CAPTURED)
    ledger.apply(CAPTURED)
    digest_of(ledger)
    assert reads == [("Scan", True, 5000)] * 3


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        (lambda ledger: ledger.card(REF), [("GetItem", True, None)]),
        (lambda ledger: ledger.kept_rows(REF, "w1"), [("Query", True, None)]),
        (lambda ledger: list(ledger.waiting_since(0, JAN_1)), [("Query", True, None)]),
        (lambda ledger: ledger.waiting(), [("Query", True, None)] * 16),
        (lambda ledger: ledger.cards(), [("Scan", True, 5000)]),
        (lambda ledger: ledger.closed_exceptions(), [("Scan", True, 5000)]),
    ],
    ids=["card", "kept-rows", "section", "waiting-list", "cards", "closed-exceptions"],
)
def test_every_read_of_cards_and_lists_is_strongly_consistent(
    table_name: str, read: Callable[[DynamoLedger], object], expected: list[Read]
) -> None:
    reads: list[Read] = []
    ledger = DynamoLedger(client_that_records(reads), table_name)
    ledger.apply(CAPTURED)
    assert reads == []
    read(ledger)
    assert reads == expected


def test_reads_go_past_the_first_page(client: DynamoDBClient, table_name: str) -> None:
    ledger = DynamoLedger(client, table_name)
    padding = Evidence("w1", "x" * 150_000)
    captures = [replace(C1, payment_ref=make_ref(n)) for n in range(20)]
    big = [replace(capture_entry(capture), evidence=(padding,)) for capture in captures]
    for capture, entry in zip(captures, big, strict=True):
        change = capture_payment(Card(capture.payment_ref), capture, JAN_1, has_rows=False)
        assert ledger.apply(replace(change, entry=entry))

    assert "LastEvaluatedKey" in client.scan(TableName=table_name)
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == big
    assert ledger.payment_statuses() == {capture.payment_ref: "CAPTURED" for capture in captures}


def exception_with(ids: int) -> ReconException:
    evidence = tuple(Evidence("w1", f"e{n:05}") for n in range(ids))
    return ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence)


def client_that_records_puts(sort_keys: list[str]) -> DynamoDBClient:
    """A client that adds the sort key of each item it puts, by itself or in a transaction."""

    def record_put(params: dict[str, Any], **_: Any) -> None:
        sort_keys.append(params["Item"]["sk"]["S"])

    def record_transaction(params: dict[str, Any], **_: Any) -> None:
        for action in params["TransactItems"]:
            record_put(action["Put"])

    client = make_client()
    events = client.meta.events
    events.register("before-parameter-build.dynamodb.PutItem", record_put)
    events.register("before-parameter-build.dynamodb.TransactWriteItems", record_transaction)
    return client


@pytest.mark.parametrize(
    ("ids", "keys"),
    [
        (1000, ["EXC"]),
        (1001, ["EVIDENCE#00001", "EXC"]),
        (2001, ["EVIDENCE#00001", "EVIDENCE#00002", "EXC"]),
    ],
)
def test_the_main_item_of_an_exception_is_written_last(
    table_name: str, ids: int, keys: list[str]
) -> None:
    written: list[str] = []
    ledger = DynamoLedger(client_that_records_puts(written), table_name)
    ledger.open(exception_with(ids))
    assert written == keys
    assert ledger.exceptions() == [exception_with(ids)]


def test_an_exception_that_lost_an_extra_item_is_an_error(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = DynamoLedger(client, table_name)
    exception = exception_with(2001)
    ledger.open(exception)
    key = {"pk": {"S": f"EXC#{exception.exception_id}"}, "sk": {"S": "EVIDENCE#00002"}}
    client.delete_item(TableName=table_name, Key=key)
    with pytest.raises(RuntimeError, match=exception.exception_id):
        ledger.exceptions()


CONFLICT, REFUSED = "TransactionConflict", "ConditionalCheckFailed"


@pytest.mark.parametrize(
    "reasons",
    [(CONFLICT, "None", "None"), ("None", CONFLICT, "None"), ("None", "None", CONFLICT)],
    ids=["card", "entry", "waiting-line"],
)
def test_a_change_is_retried_while_one_of_its_items_is_contended(
    client: DynamoDBClient, table_name: str, reasons: tuple[str, ...]
) -> None:
    fault = client_error("TransactionCanceledException", reasons)
    faulty, sleeps = FaultyClient(client, [fault] * 2), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)
    assert ledger.apply(CAPTURED) is True
    assert (faulty.calls, len(sleeps)) == (3, 2)
    assert ledger.card(REF) == CAPTURED.after


@pytest.mark.parametrize(
    ("reasons", "calls"),
    [
        # The card has moved, whatever happens to the rest. The others are tried again.
        pytest.param((REFUSED, CONFLICT, "None"), 1, id="refused-by-the-card"),
        pytest.param(("None", REFUSED, CONFLICT), 2, id="conflict-elsewhere"),
        pytest.param((CONFLICT, REFUSED, "None"), 2, id="conflict-on-the-card"),
    ],
)
def test_a_change_that_is_refused_during_a_conflict_ends_as_false(
    client: DynamoDBClient, table_name: str, reasons: tuple[str, ...], calls: int
) -> None:
    ledger = DynamoLedger(client, table_name)
    assert ledger.apply(CAPTURED) is True
    fault = client_error("TransactionCanceledException", reasons)
    faulty, sleeps = FaultyClient(client, [fault]), list[float]()
    assert ledger_on(faulty, table_name, sleeps).apply(CAPTURED) is False
    assert (faulty.calls, len(sleeps)) == (calls, calls - 1)
    assert ledger.entries() == [CAPTURED.entry]


def test_a_conflict_that_hides_an_absent_entry_ends_as_false_without_a_write(
    client: DynamoDBClient, table_name: str
) -> None:
    reasons = (CONFLICT, REFUSED, "None")
    faulty = FaultyClient(client, [client_error("TransactionCanceledException", reasons)])
    ledger = ledger_on(faulty, table_name, [])
    # The capture that it needs is not there.
    assert ledger.apply(settle(CAPTURED.after, Match(C1, LATE))) is False
    assert faulty.calls == 2
    assert not any(contents(ledger))


def test_a_change_whose_response_is_lost_is_found_on_the_card(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = ledger_on(FaultyClient(client, [LOST_RESPONSE], after_write=True), table_name, [])
    with pytest.raises(ReadTimeoutError):
        ledger.apply(CAPTURED)
    assert ledger.apply(CAPTURED) is False
    assert ledger.card(REF) == CAPTURED.after
    assert ledger.entries() == [CAPTURED.entry]


class MeetsAHalfFinishedWrite(FaultyClient):
    """Another writer is in the middle of its transaction, and finishes before the second try.

    AWS documents that some items of such a transaction can be read as new and others as old. Here
    the entry is there, and the card is still held and read as it was. DynamoDB Local runs one
    transaction after another, so it never shows this.
    """

    def __init__(self, client: DynamoDBClient, finish: Callable[[], None]) -> None:
        super().__init__(client, [])
        self._finish = finish

    def transact_write_items(self, **request: Any) -> Any:
        if self.calls == 0:
            self.calls += 1
            reasons = [
                REFUSED if "Put" in action and "entry_id" in action["Put"]["Item"] else CONFLICT
                for action in request["TransactItems"]
            ]
            assert REFUSED in reasons
            raise client_error("TransactionCanceledException", reasons)
        if self.calls == 1:
            self._finish()
        return super().transact_write_items(**request)


def test_a_repeated_capture_is_not_a_conflict_while_the_first_is_being_written(
    client: DynamoDBClient, table_name: str
) -> None:
    def post_on(ledger: DynamoLedger) -> None:
        post_facts(ledger, workers=1)([C1], [], JAN_1)

    other = DynamoLedger(client, table_name)
    faulty = MeetsAHalfFinishedWrite(client, lambda: post_on(other))

    post_on(ledger_on(faulty, table_name, []))

    assert faulty.calls == 2
    assert other.cards() == [CAPTURED.after]
    assert other.entries() == [CAPTURED.entry]


def test_a_second_payout_is_a_duplicate_while_the_first_is_being_written(
    client: DynamoDBClient, table_name: str
) -> None:
    second = replace(LATE, window_id="w10")
    other = DynamoLedger(client, table_name)
    post_facts(other, workers=1)([C1], [], JAN_1)

    def settle_first() -> None:
        post_facts(other, workers=1)([], [LATE], JAN_1)

    faulty = MeetsAHalfFinishedWrite(client, settle_first)

    post_facts(ledger_on(faulty, table_name, []), workers=1)([], [second], JAN_1)

    assert other.card(REF).settled_by == LATE.evidence
    evidence = (LATE.evidence, second.evidence)
    assert other.exceptions() == [ReconException("w10", ReasonCode.DUPLICATE_ROW, evidence)]


def test_hooks_tell_entries_from_other_changes_and_from_exceptions(
    client: DynamoDBClient, table_name: str
) -> None:
    calls: list[tuple[str, int]] = []
    reader = DynamoLedger(client, table_name)
    ledger = DynamoLedger(
        client, table_name, hook=lambda point: calls.append((point, reader.card(REF).revision))
    )

    def points_of(change: Change) -> list[tuple[str, int]]:
        calls.clear()
        ledger.apply(change)
        return list(calls)

    noted = note_window(Card(REF), "w9")
    assert points_of(noted) == [("before_change", 0), ("after_change", 1)]
    assert points_of(noted) == [("before_change", 1)]
    captured = capture_payment(noted.after, C1, JAN_1, has_rows=False)
    assert points_of(captured) == [("before_post", 1), ("after_post", 2)]
    assert points_of(captured) == [("before_post", 2)]
    assert points_of(settle(captured.after, Match(C1, LATE))) == [
        ("before_post", 2),
        ("after_post", 3),
    ]

    seen: list[tuple[str, int, int]] = []
    ledger = DynamoLedger(
        client,
        table_name,
        hook=lambda point: seen.append(
            (point, len(reader.exceptions()), len(reader.closed_exceptions()))
        ),
    )
    ledger.open(exception_with(1))
    ledger.close(Closing(exception_with(1), closed_by=C1.evidence))
    ledger.close(Closing(exception_with(1), closed_by=C1.evidence))
    assert seen == [
        ("before_exception", 0, 0),
        ("before_exception", 1, 0),
        ("before_exception", 0, 1),
    ]


def open_it(ledger: DynamoLedger, e: ReconException) -> None:
    ledger.open(e)


def close_it(ledger: DynamoLedger, e: ReconException) -> None:
    ledger.close(Closing(e, closed_by=C1.evidence))


@pytest.mark.parametrize("write", [open_it, close_it])
def test_an_exception_that_is_only_partly_written_is_not_read(
    client: DynamoDBClient, table_name: str, write: Callable[[DynamoLedger, ReconException], None]
) -> None:
    exception = exception_with(2001)
    ledger = ledger_on(FaultyClient(client, [LOST_RESPONSE]), table_name, [])
    with pytest.raises(ReadTimeoutError):
        write(ledger, exception)
    # The extra items are there, and the main item is not.
    assert client.scan(TableName=table_name, Select="COUNT")["Count"] == 2
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == []

    write(ledger, exception)

    [stored] = [*ledger.exceptions(), *(c.exception for c in ledger.closed_exceptions())]
    assert stored == exception


def test_exceptions_are_written_while_a_change_holds_them(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    ledger = DynamoLedger(cast(DynamoDBClient, contended), table_name)
    ledger.apply(CAPTURED)
    exception = missing_in_settlement(C1)
    overdue = flag_overdue(CAPTURED.after)
    paid = settle(overdue.after, Match(C1, LATE))
    ledger.apply(overdue)
    start = Barrier(9)

    def at_once(write: Callable[[], object]) -> object:
        start.wait()
        return write()

    with ThreadPoolExecutor(9) as pool:
        writes = [pool.submit(at_once, lambda: ledger.open(exception)) for _ in range(8)]
        assert pool.submit(at_once, lambda: ledger.apply(paid)).result() is True
        for write in writes:
            write.result()

    assert contended.conflicts > 0
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [paid.closes]
