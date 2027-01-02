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

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.journal_entry import build_capture_entry
from domain.models.payment_card import (
    CaseRef,
    ExceptionClosing,
    PaymentCard,
    PaymentChange,
    capture_payment,
    flag_payment_overdue,
    note_window_on_card,
    settle_payment,
    settle_payment_by_case,
)
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_garbled_reference_exception,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from external.dynamodb.adapters.items import from_card, from_closing
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from tests.assembly import build_fact_posting_service
from tests.contention import ContendedClient
from tests.fakes import contents, digest_of
from tests.faults import AnswersInPieces, FaultyClient, cancelled, client_error

pytestmark = pytest.mark.db

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)
C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
LATE = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")
# Three writes: the entry, the card and the line on the waiting list.
CAPTURED = capture_payment(PaymentCard(REF), C1, JAN_1, has_rows=False)

LOST_RESPONSE = ReadTimeoutError(endpoint_url="http://127.0.0.1:18000")
WRITES = {"PutItem", "TransactWriteItems"}


def ledger_on(
    faulty: FaultyClient | AnswersInPieces, table: str, sleeps: list[float]
) -> LedgerDynamoDbAdapter:
    return LedgerDynamoDbAdapter(cast(DynamoDBClient, faulty), table, sleep=sleeps.append)


def assert_grow_to_the_longest(sleeps: list[float]) -> None:
    """The delays double up to 1.28 s, and each is then made up to twice as long."""
    shortest = [0.02, 0.04, 0.08, 0.16, 0.32, 0.64, *[1.28] * 5]
    for delay, least in zip(sleeps, shortest, strict=True):
        assert least <= delay <= 2 * least
    # Also the longest ones differ, so that competing writers do not meet again.
    assert len(set(sleeps)) == len(sleeps)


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
    assert ledger.apply_payment_change(CAPTURED) is True
    assert ledger.list_entries() == [CAPTURED.entry]
    assert len(sleeps) == 2
    assert 0.02 <= sleeps[0] <= 0.04 <= sleeps[1] <= 0.08


def test_contention_that_never_ends_is_raised_after_twelve_attempts(
    client: DynamoDBClient, table_name: str
) -> None:
    fault = cancelled("TransactionConflict", "None")
    faulty, sleeps = FaultyClient(client, [fault] * 100), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)
    with pytest.raises(ClientError) as raised:
        ledger.apply_payment_change(CAPTURED)
    assert raised.value is fault
    assert (faulty.calls, len(sleeps)) == (12, 11)
    assert ledger.list_entries() == []
    assert_grow_to_the_longest(sleeps)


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
        ledger_on(faulty, table_name, []).apply_payment_change(CAPTURED)
    assert raised.value is fault
    assert faulty.calls == 1


type Read = tuple[str, bool, int | None]


def client_that_records(reads: list[Read]) -> DynamoDBClient:
    """A client that adds the name of each read, whether it is consistent, and its limit."""

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name not in WRITES:
            # A batch says it for each table.
            requests = params.get("RequestItems", {"": params}).values()
            consistent = all(request.get("ConsistentRead", False) for request in requests)
            reads.append((model.name, consistent, params.get("Limit")))

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    return client


def test_every_read_is_strongly_consistent_and_limits_its_pages(table_name: str) -> None:
    # DynamoDB Local always returns the latest data, so the requests are checked instead.
    reads: list[Read] = []
    ledger = LedgerDynamoDbAdapter(client_that_records(reads), table_name)
    ledger.apply_payment_change(CAPTURED)
    ledger.apply_payment_change(CAPTURED)
    digest_of(ledger)
    assert reads == [("Scan", True, 5000)] * 3


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        (lambda ledger: ledger.get_payment_card(REF), [("GetItem", True, None)]),
        (lambda ledger: ledger.list_payment_cards_by_ref([REF]), [("BatchGetItem", True, None)]),
        (lambda ledger: ledger.list_early_rows(REF, "w1"), [("Query", True, None)]),
        (lambda ledger: list(ledger.list_waiting_payment_refs(0, JAN_1)), [("Query", True, None)]),
        (lambda ledger: ledger.list_waiting_payments(), [("Query", True, None)] * 16),
        (lambda ledger: ledger.list_payment_cards(), [("Scan", True, 5000)]),
        (lambda ledger: ledger.list_closed_exceptions(), [("Scan", True, 5000)]),
    ],
    ids=["card", "cards-of", "kept-rows", "section", "waiting-list", "cards", "closed-exceptions"],
)
def test_every_read_of_cards_and_lists_is_strongly_consistent(
    table_name: str, read: Callable[[LedgerDynamoDbAdapter], object], expected: list[Read]
) -> None:
    reads: list[Read] = []
    ledger = LedgerDynamoDbAdapter(client_that_records(reads), table_name)
    ledger.apply_payment_change(CAPTURED)
    assert reads == []
    read(ledger)
    assert reads == expected


def test_reads_go_past_the_first_page(client: DynamoDBClient, table_name: str) -> None:
    ledger = LedgerDynamoDbAdapter(client, table_name)
    padding = Evidence("w1", "x" * 150_000)
    captures = [replace(C1, payment_ref=make_ref(n)) for n in range(20)]
    big = [replace(build_capture_entry(capture), evidence=(padding,)) for capture in captures]
    for capture, entry in zip(captures, big, strict=True):
        change = capture_payment(PaymentCard(capture.payment_ref), capture, JAN_1, has_rows=False)
        assert ledger.apply_payment_change(replace(change, entry=entry))

    assert "LastEvaluatedKey" in client.scan(TableName=table_name)
    assert sorted(ledger.list_entries(), key=lambda e: e.entry_id) == big
    assert ledger.list_payment_statuses() == {
        capture.payment_ref: "CAPTURED" for capture in captures
    }


def store_cards(
    client: DynamoDBClient, table: str, count: int, windows: int
) -> dict[str, PaymentCard]:
    """Cards that have noted `windows` windows each, by their references."""
    noted = frozenset(f"{n:04}".ljust(128, "x") for n in range(windows))
    cards = [
        PaymentCard(make_ref(number), revision=1, noted_windows=noted) for number in range(count)
    ]
    for card in cards:
        client.put_item(TableName=table, Item=from_card(card))
    return {card.payment_ref: card for card in cards}


def test_keys_that_a_batch_leaves_unread_are_asked_for_again(
    client: DynamoDBClient, table_name: str
) -> None:
    cards = store_cards(client, table_name, count=250, windows=1)
    reads: list[Read] = []
    pieces, sleeps = AnswersInPieces(client_that_records(reads), size=40), list[float]()

    assert ledger_on(pieces, table_name, sleeps).list_payment_cards_by_ref(list(cards)) == cards

    # Three batches, and only what is left of each is asked for again.
    assert sorted(pieces.requests) == sorted([100, 60, 20, 100, 60, 20, 50, 10])
    assert set(reads) == {("BatchGetItem", True, None)}
    # Each batch waits by itself: all three once, and two of them a second time, for longer.
    assert len(sleeps) == 5
    assert min(sleeps) >= 0.02
    assert sum(delay > 0.04 for delay in sleeps) == 2
    assert max(sleeps) <= 0.08


def test_keys_that_stay_unread_are_an_error_after_twelve_attempts(
    client: DynamoDBClient, table_name: str
) -> None:
    pieces, sleeps = AnswersInPieces(client, size=0), list[float]()
    with pytest.raises(RuntimeError, match="1 of 1 keys"):
        ledger_on(pieces, table_name, sleeps).list_payment_cards_by_ref([REF])
    assert pieces.requests == [1] * 12
    assert_grow_to_the_longest(sleeps)


def test_cards_that_are_too_large_for_one_response_are_all_read(
    client: DynamoDBClient, table_name: str
) -> None:
    # About 23 MB. Like AWS, DynamoDB Local answers with 16 MB at most.
    cards = store_cards(client, table_name, count=60, windows=2900)
    sleeps: list[float] = []
    ledger = LedgerDynamoDbAdapter(client, table_name, sleep=sleeps.append)
    assert ledger.list_payment_cards_by_ref(list(cards)) == cards
    assert len(sleeps) == 1


class MeetingClient:
    """The real client, except that no batch is read before there are as many as `batches`."""

    def __init__(self, client: DynamoDBClient, batches: int) -> None:
        self._client = client
        self._met = Barrier(batches)

    def batch_get_item(self, **request: Any) -> Any:
        self._met.wait(timeout=5)
        return self._client.batch_get_item(**request)


def test_eight_batches_are_read_at_once(client: DynamoDBClient, table_name: str) -> None:
    meeting = MeetingClient(client, batches=8)
    ledger = LedgerDynamoDbAdapter(cast(DynamoDBClient, meeting), table_name)
    refs = [make_ref(number) for number in range(800)]
    assert ledger.list_payment_cards_by_ref(refs) == {ref: PaymentCard(ref) for ref in refs}


def exception_with(ids: int) -> ReconciliationException:
    evidence = tuple(Evidence("w1", f"e{n:05}") for n in range(ids))
    return ReconciliationException("w1", ExceptionReason.DUPLICATE_ROW, evidence)


def client_that_records_puts(sort_keys: list[str]) -> DynamoDBClient:
    """A client that adds the sort key of each item it puts, by itself or in a transaction."""

    def record_put(params: dict[str, Any], **_: Any) -> None:
        sort_keys.append(params["Item"]["sk"]["S"])

    def record_transaction(params: dict[str, Any], **_: Any) -> None:
        for action in params["TransactItems"]:
            record_put(action["Put"])

    client = build_local_dynamodb_client()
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
    ledger = LedgerDynamoDbAdapter(client_that_records_puts(written), table_name)
    ledger.open_exception(exception_with(ids))
    assert written == keys
    assert ledger.list_open_exceptions() == [exception_with(ids)]


def test_an_exception_that_lost_an_extra_item_is_an_error(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = LedgerDynamoDbAdapter(client, table_name)
    exception = exception_with(2001)
    ledger.open_exception(exception)
    key = {"pk": {"S": f"EXC#{exception.exception_id}"}, "sk": {"S": "EVIDENCE#00002"}}
    client.delete_item(TableName=table_name, Key=key)
    with pytest.raises(RuntimeError, match=exception.exception_id):
        ledger.list_open_exceptions()


def stored_item(client: DynamoDBClient, table: str, pk: str, sk: str) -> dict[str, Any]:
    key = {"pk": {"S": pk}, "sk": {"S": sk}}
    return client.get_item(TableName=table, Key=key, ConsistentRead=True)["Item"]


def test_a_case_is_stored_by_its_number_on_the_card_and_on_what_it_closed(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = LedgerDynamoDbAdapter(client, table_name)
    row = replace(LATE, payment_ref="PAY-0000000001-96")
    garbled = build_garbled_reference_exception(row)
    overdue = flag_payment_overdue(CAPTURED.after)
    for change in (
        CAPTURED,
        overdue,
        settle_payment_by_case(overdue.after, C1, row, garbled, CaseRef(7)),
    ):
        assert ledger.apply_payment_change(change) is True

    assert stored_item(client, table_name, f"PAYMENT#{REF}", "PAYMENT")["case"] == {"N": "7"}
    for exception in (garbled, build_missing_in_settlement_exception(C1)):
        item = stored_item(client, table_name, f"EXC#{exception.exception_id}", "EXC")
        assert item["closed_by"] == {"M": {"case": {"N": "7"}}}


def test_what_was_stored_before_there_were_cases_is_read_and_written_as_before(
    client: DynamoDBClient, table_name: str
) -> None:
    paid = settle_payment(flag_payment_overdue(CAPTURED.after).after, PaymentMatch(C1, LATE))
    [closing] = paid.closes
    row = {"M": {"window_id": {"S": "w9"}, "event_id": {"S": "r1"}}}
    sale = {"M": {"window_id": {"S": "w1"}, "event_id": {"S": "c1"}}}
    card: dict[str, Any] = {
        "pk": {"S": f"PAYMENT#{REF}"},
        "sk": {"S": "PAYMENT"},
        "payment_ref": {"S": REF},
        "revision": {"N": "3"},
        "capture": {
            "M": {
                **sale["M"],
                "payment_ref": {"S": REF},
                "amount_minor": {"N": "1000"},
                "currency": {"S": "USD"},
                "expected_fee_minor": {"N": "30"},
            }
        },
        "window_date": {"S": "2027-01-01"},
        "status": {"S": "SETTLED"},
        "settled_by": row,
    }
    exception: dict[str, Any] = {
        "pk": {"S": f"EXC#{closing.exception.exception_id}"},
        "sk": {"S": "EXC"},
        "window_id": {"S": "w1"},
        "reason": {"S": "missing_in_settlement"},
        "evidence": {"L": [sale]},
        "closed_by": row,
    }
    for item in (card, exception):
        client.put_item(TableName=table_name, Item=item)

    ledger = LedgerDynamoDbAdapter(client, table_name)
    assert ledger.get_payment_card(REF) == paid.after
    assert ledger.list_closed_exceptions() == [closing]
    assert from_card(paid.after) == card
    assert from_closing(closing) == [exception]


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
    assert ledger.apply_payment_change(CAPTURED) is True
    assert (faulty.calls, len(sleeps)) == (3, 2)
    assert ledger.get_payment_card(REF) == CAPTURED.after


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
    ledger = LedgerDynamoDbAdapter(client, table_name)
    assert ledger.apply_payment_change(CAPTURED) is True
    fault = client_error("TransactionCanceledException", reasons)
    faulty, sleeps = FaultyClient(client, [fault]), list[float]()
    assert ledger_on(faulty, table_name, sleeps).apply_payment_change(CAPTURED) is False
    assert (faulty.calls, len(sleeps)) == (calls, calls - 1)
    assert ledger.list_entries() == [CAPTURED.entry]


def test_a_conflict_that_hides_an_absent_entry_ends_as_false_without_a_write(
    client: DynamoDBClient, table_name: str
) -> None:
    reasons = (CONFLICT, REFUSED, "None")
    faulty = FaultyClient(client, [client_error("TransactionCanceledException", reasons)])
    ledger = ledger_on(faulty, table_name, [])
    # The capture that it needs is not there.
    assert (
        ledger.apply_payment_change(settle_payment(CAPTURED.after, PaymentMatch(C1, LATE))) is False
    )
    assert faulty.calls == 2
    assert not any(contents(ledger))


def test_a_change_whose_response_is_lost_is_found_on_the_card(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = ledger_on(FaultyClient(client, [LOST_RESPONSE], after_write=True), table_name, [])
    with pytest.raises(ReadTimeoutError):
        ledger.apply_payment_change(CAPTURED)
    assert ledger.apply_payment_change(CAPTURED) is False
    assert ledger.get_payment_card(REF) == CAPTURED.after
    assert ledger.list_entries() == [CAPTURED.entry]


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
    def post_on(ledger: LedgerDynamoDbAdapter) -> None:
        build_fact_posting_service(ledger, workers=1).post_facts([C1], [], JAN_1)

    other = LedgerDynamoDbAdapter(client, table_name)
    faulty = MeetsAHalfFinishedWrite(client, lambda: post_on(other))

    post_on(ledger_on(faulty, table_name, []))

    assert faulty.calls == 2
    assert other.list_payment_cards() == [CAPTURED.after]
    assert other.list_entries() == [CAPTURED.entry]


def test_a_second_payout_is_a_duplicate_while_the_first_is_being_written(
    client: DynamoDBClient, table_name: str
) -> None:
    second = replace(LATE, window_id="w10")
    other = LedgerDynamoDbAdapter(client, table_name)
    build_fact_posting_service(other, workers=1).post_facts([C1], [], JAN_1)

    def settle_first() -> None:
        build_fact_posting_service(other, workers=1).post_facts([], [LATE], JAN_1)

    faulty = MeetsAHalfFinishedWrite(client, settle_first)

    build_fact_posting_service(ledger_on(faulty, table_name, []), workers=1).post_facts(
        [], [second], JAN_1
    )

    assert other.get_payment_card(REF).settled_by == LATE.evidence
    evidence = (LATE.evidence, second.evidence)
    assert other.list_open_exceptions() == [
        ReconciliationException("w10", ExceptionReason.DUPLICATE_ROW, evidence)
    ]


def test_hooks_tell_entries_from_other_changes_and_from_exceptions(
    client: DynamoDBClient, table_name: str
) -> None:
    calls: list[tuple[str, int]] = []
    reader = LedgerDynamoDbAdapter(client, table_name)
    ledger = LedgerDynamoDbAdapter(
        client,
        table_name,
        hook=lambda point: calls.append((point, reader.get_payment_card(REF).revision)),
    )

    def points_of(change: PaymentChange) -> list[tuple[str, int]]:
        calls.clear()
        ledger.apply_payment_change(change)
        return list(calls)

    noted = note_window_on_card(PaymentCard(REF), "w9")
    assert points_of(noted) == [("before_change", 0), ("after_change", 1)]
    assert points_of(noted) == [("before_change", 1)]
    captured = capture_payment(noted.after, C1, JAN_1, has_rows=False)
    assert points_of(captured) == [("before_post", 1), ("after_post", 2)]
    assert points_of(captured) == [("before_post", 2)]
    assert points_of(settle_payment(captured.after, PaymentMatch(C1, LATE))) == [
        ("before_post", 2),
        ("after_post", 3),
    ]

    seen: list[tuple[str, int, int]] = []
    ledger = LedgerDynamoDbAdapter(
        client,
        table_name,
        hook=lambda point: seen.append(
            (point, len(reader.list_open_exceptions()), len(reader.list_closed_exceptions()))
        ),
    )
    ledger.open_exception(exception_with(1))
    ledger.close_exception(ExceptionClosing(exception_with(1), closed_by=C1.evidence))
    ledger.close_exception(ExceptionClosing(exception_with(1), closed_by=C1.evidence))
    assert seen == [
        ("before_exception", 0, 0),
        ("before_exception", 1, 0),
        ("before_exception", 0, 1),
    ]


def open_it(ledger: LedgerDynamoDbAdapter, e: ReconciliationException) -> None:
    ledger.open_exception(e)


def close_it(ledger: LedgerDynamoDbAdapter, e: ReconciliationException) -> None:
    ledger.close_exception(ExceptionClosing(e, closed_by=C1.evidence))


@pytest.mark.parametrize("write", [open_it, close_it])
def test_an_exception_that_is_only_partly_written_is_not_read(
    client: DynamoDBClient,
    table_name: str,
    write: Callable[[LedgerDynamoDbAdapter, ReconciliationException], None],
) -> None:
    exception = exception_with(2001)
    ledger = ledger_on(FaultyClient(client, [LOST_RESPONSE]), table_name, [])
    with pytest.raises(ReadTimeoutError):
        write(ledger, exception)
    # The extra items are there, and the main item is not.
    assert client.scan(TableName=table_name, Select="COUNT")["Count"] == 2
    assert ledger.list_open_exceptions() == []
    assert ledger.list_closed_exceptions() == []

    write(ledger, exception)

    [stored] = [
        *ledger.list_open_exceptions(),
        *(c.exception for c in ledger.list_closed_exceptions()),
    ]
    assert stored == exception


def test_exceptions_are_written_while_a_change_holds_them(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    ledger = LedgerDynamoDbAdapter(cast(DynamoDBClient, contended), table_name)
    ledger.apply_payment_change(CAPTURED)
    exception = build_missing_in_settlement_exception(C1)
    overdue = flag_payment_overdue(CAPTURED.after)
    paid = settle_payment(overdue.after, PaymentMatch(C1, LATE))
    ledger.apply_payment_change(overdue)
    start = Barrier(9)

    def at_once(write: Callable[[], object]) -> object:
        start.wait()
        return write()

    with ThreadPoolExecutor(9) as pool:
        writes = [pool.submit(at_once, lambda: ledger.open_exception(exception)) for _ in range(8)]
        assert pool.submit(at_once, lambda: ledger.apply_payment_change(paid)).result() is True
        for write in writes:
            write.result()

    assert contended.conflicts > 0
    assert ledger.list_open_exceptions() == []
    assert ledger.list_closed_exceptions() == list(paid.closes)
