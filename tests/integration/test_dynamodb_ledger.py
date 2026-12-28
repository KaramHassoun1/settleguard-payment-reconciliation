"""Failures that only the DynamoDB ledger can meet, injected around the real client."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.client import make_client
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.application.ports import PostResult
from settleguard.domain.errors import PostingConflict
from settleguard.domain.journal import Entry
from settleguard.domain.matching import ReasonCode, ReconException
from settleguard.domain.refs import make_ref
from tests.fakes import digest_of
from tests.faults import FaultyClient, cancelled, client_error

pytestmark = pytest.mark.db

LOST_RESPONSE = ReadTimeoutError(endpoint_url="http://127.0.0.1:18000")
WRITES = {"PutItem", "TransactWriteItems"}


def ledger_on(faulty: FaultyClient, table: str, sleeps: list[float]) -> DynamoLedger:
    return DynamoLedger(cast(DynamoDBClient, faulty), table, sleep=sleeps.append)


def test_retry_after_a_lost_response_finds_the_entry(
    client: DynamoDBClient, table_name: str, cap: Entry
) -> None:
    ledger = ledger_on(FaultyClient(client, [LOST_RESPONSE], after_write=True), table_name, [])
    with pytest.raises(ReadTimeoutError):
        ledger.post(cap)
    assert ledger.post(cap) is PostResult.ALREADY_POSTED
    assert ledger.entries() == [cap]


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(cancelled("TransactionConflict", "None"), id="entry"),
        pytest.param(cancelled("None", "TransactionConflict"), id="payment"),
        pytest.param(client_error("TransactionInProgressException"), id="in progress"),
        pytest.param(cancelled("ThrottlingError", "None"), id="throttled"),
        pytest.param(cancelled("None", "ProvisionedThroughputExceeded"), id="over capacity"),
    ],
)
def test_contention_is_retried_with_growing_delays(
    client: DynamoDBClient, table_name: str, cap: Entry, fault: ClientError
) -> None:
    sleeps: list[float] = []
    ledger = ledger_on(FaultyClient(client, [fault] * 2), table_name, sleeps)
    assert ledger.post(cap) is PostResult.POSTED
    assert ledger.entries() == [cap]
    assert len(sleeps) == 2
    assert 0.02 <= sleeps[0] <= 0.04 <= sleeps[1] <= 0.08


def test_a_conflict_that_hides_an_identical_entry_ends_as_already_posted(
    client: DynamoDBClient, table_name: str, cap: Entry
) -> None:
    DynamoLedger(client, table_name).post(cap)
    # A racing post of the same entry has moved the payment, but still holds the entry.
    faulty = FaultyClient(client, [cancelled("TransactionConflict", "ConditionalCheckFailed")])
    ledger = ledger_on(faulty, table_name, [])
    assert ledger.post(cap) is PostResult.ALREADY_POSTED
    assert faulty.calls == 2
    assert ledger.entries() == [cap]


def test_a_conflict_that_hides_an_absent_entry_ends_as_a_posting_conflict(
    client: DynamoDBClient, table_name: str, stl: Entry
) -> None:
    faulty = FaultyClient(client, [cancelled("TransactionConflict", "ConditionalCheckFailed")])
    ledger = ledger_on(faulty, table_name, [])
    with pytest.raises(PostingConflict):
        ledger.post(stl)
    assert faulty.calls == 2
    assert ledger.entries() == []
    assert ledger.payment_statuses() == {}


@pytest.mark.parametrize("identical", [True, False])
def test_a_known_entry_decides_even_if_the_payment_is_contended(
    client: DynamoDBClient, table_name: str, cap: Entry, identical: bool
) -> None:
    DynamoLedger(client, table_name).post(cap)
    key = {"pk": {"S": f"ENTRY#{cap.entry_id}"}, "sk": {"S": "ENTRY"}}
    stored = client.get_item(TableName=table_name, Key=key)["Item"]
    fault = cancelled("ConditionalCheckFailed", "TransactionConflict", stored)
    faulty, sleeps = FaultyClient(client, [fault]), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)

    if identical:
        assert ledger.post(cap) is PostResult.ALREADY_POSTED
    else:
        with pytest.raises(PostingConflict):
            ledger.post(replace(cap, evidence_ids=("other",)))

    # Answered from the refusal itself, with no retry.
    assert (faulty.calls, sleeps) == (1, [])
    assert ledger.entries() == [cap]


def test_contention_that_never_ends_is_raised_after_twelve_attempts(
    client: DynamoDBClient, table_name: str, cap: Entry
) -> None:
    fault = cancelled("TransactionConflict", "None")
    faulty, sleeps = FaultyClient(client, [fault] * 100), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)
    with pytest.raises(ClientError) as raised:
        ledger.post(cap)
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
            cancelled("ValidationError", "ConditionalCheckFailed"), id="entry state unknown"
        ),
        pytest.param(client_error("ResourceNotFoundException"), id="other error"),
    ],
)
def test_other_failures_are_raised_at_once(
    client: DynamoDBClient, table_name: str, cap: Entry, fault: ClientError
) -> None:
    faulty = FaultyClient(client, [fault])
    with pytest.raises(ClientError) as raised:
        ledger_on(faulty, table_name, []).post(cap)
    assert raised.value is fault
    assert faulty.calls == 1


def test_hooks_surround_new_writes_only(
    client: DynamoDBClient, table_name: str, cap: Entry, stl: Entry
) -> None:
    calls: list[tuple[str, int]] = []
    reader = DynamoLedger(client, table_name)
    ledger = DynamoLedger(
        client, table_name, hook=lambda point: calls.append((point, len(reader.entries())))
    )
    ledger.post(cap)
    ledger.post(cap)
    with pytest.raises(PostingConflict):
        ledger.post(replace(stl, payment_ref=make_ref(2)))
    assert calls == [("before_post", 0), ("after_post", 1), ("before_post", 1), ("before_post", 1)]


def test_every_read_is_strongly_consistent_and_limits_its_pages(
    table_name: str, cap: Entry
) -> None:
    # DynamoDB Local always returns the latest data, so the requests are checked instead.
    reads: list[tuple[str, bool, int | None]] = []

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name not in WRITES:
            reads.append((model.name, params.get("ConsistentRead", False), params.get("Limit")))

    client = make_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    ledger = DynamoLedger(client, table_name)
    ledger.post(cap)
    ledger.post(cap)
    digest_of(ledger)
    assert reads == [("Scan", True, 5000)] * 3


def test_reads_go_past_the_first_page(client: DynamoDBClient, table_name: str, cap: Entry) -> None:
    ledger = DynamoLedger(client, table_name)
    padding = "x" * 150_000
    big = [
        replace(cap, entry_id=f"capture:{n:02}", payment_ref=make_ref(n), evidence_ids=(padding,))
        for n in range(20)
    ]
    for entry in big:
        ledger.post(entry)

    assert "LastEvaluatedKey" in client.scan(TableName=table_name)
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == big
    assert ledger.payment_statuses() == {entry.payment_ref: "CAPTURED" for entry in big}


def exception_with(ids: int) -> ReconException:
    evidence = tuple(f"e{n:05}" for n in range(ids))
    return ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence)


def client_that_sees_puts(handler: Callable[[str], None]) -> DynamoDBClient:
    """A client that calls `handler` with the sort key of each item before putting it."""

    def see(params: dict[str, Any], **_: Any) -> None:
        handler(params["Item"]["sk"]["S"])

    client = make_client()
    client.meta.events.register("before-parameter-build.dynamodb.PutItem", see)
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
    ledger = DynamoLedger(client_that_sees_puts(written.append), table_name)
    ledger.put_exception(exception_with(ids))
    assert written == keys
    assert ledger.exceptions() == [exception_with(ids)]


def test_an_exception_whose_main_item_is_missing_is_not_read(table_name: str) -> None:
    faults = iter([LOST_RESPONSE])

    def fail_the_main_item_once(sort_key: str) -> None:
        if sort_key == "EXC" and (fault := next(faults, None)):
            raise fault

    ledger = DynamoLedger(client_that_sees_puts(fail_the_main_item_once), table_name)
    with pytest.raises(ReadTimeoutError):
        ledger.put_exception(exception_with(2001))
    assert ledger.exceptions() == []
    ledger.put_exception(exception_with(2001))
    assert ledger.exceptions() == [exception_with(2001)]


def test_an_exception_that_lost_an_extra_item_is_an_error(
    client: DynamoDBClient, table_name: str
) -> None:
    ledger = DynamoLedger(client, table_name)
    exception = exception_with(2001)
    ledger.put_exception(exception)
    key = {"pk": {"S": f"EXC#{exception.exception_id}"}, "sk": {"S": "EVIDENCE#00002"}}
    client.delete_item(TableName=table_name, Key=key)
    with pytest.raises(RuntimeError, match=exception.exception_id):
        ledger.exceptions()
