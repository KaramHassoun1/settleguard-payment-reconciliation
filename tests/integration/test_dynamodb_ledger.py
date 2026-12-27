"""Failures that only the DynamoDB ledger can meet, injected around the real client."""

from collections.abc import Iterable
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
from settleguard.domain.refs import make_ref
from tests.fakes import digest_of

pytestmark = pytest.mark.db

LOST_RESPONSE = ReadTimeoutError(endpoint_url="http://127.0.0.1:18000")
WRITES = {"PutItem", "TransactWriteItems"}


def client_error(code: str, reasons: Iterable[str] = ()) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "injected"},
        "CancellationReasons": [{"Code": reason} for reason in reasons],
    }
    return ClientError(response, "TransactWriteItems")


def cancelled(entry_reason: str, payment_reason: str) -> ClientError:
    return client_error("TransactionCanceledException", (entry_reason, payment_reason))


class FaultyClient:
    """The real client, except that the first calls to transact_write_items fail."""

    def __init__(
        self, client: DynamoDBClient, faults: Iterable[Exception], after_write: bool = False
    ) -> None:
        self._client = client
        self._faults = iter(faults)
        self._after_write = after_write
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def transact_write_items(self, **request: Any) -> Any:
        self.calls += 1
        fault = next(self._faults, None)
        if fault is None or self._after_write:
            response = self._client.transact_write_items(**request)
        if fault is not None:
            raise fault
        return response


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


def test_contention_that_never_ends_is_raised_after_eight_attempts(
    client: DynamoDBClient, table_name: str, cap: Entry
) -> None:
    fault = cancelled("TransactionConflict", "None")
    faulty, sleeps = FaultyClient(client, [fault] * 100), list[float]()
    ledger = ledger_on(faulty, table_name, sleeps)
    with pytest.raises(ClientError) as raised:
        ledger.post(cap)
    assert raised.value is fault
    assert (faulty.calls, len(sleeps)) == (8, 7)
    assert ledger.entries() == []


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(cancelled("ValidationError", "None"), id="other reason"),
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


def test_every_read_is_strongly_consistent(table_name: str, cap: Entry) -> None:
    # DynamoDB Local always returns the latest data, so the requests are checked instead.
    reads: list[tuple[str, bool]] = []

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name not in WRITES:
            reads.append((model.name, params.get("ConsistentRead", False)))

    client = make_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    ledger = DynamoLedger(client, table_name)
    ledger.post(cap)
    ledger.post(cap)
    digest_of(ledger)
    assert reads == [("Scan", True)] * 3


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
