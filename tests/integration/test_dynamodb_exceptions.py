"""What only the exceptions in DynamoDB can get wrong."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial
from itertools import count, islice
from threading import Barrier
from typing import Any, cast

import pytest
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.payment_card import (
    ExceptionClosing,
    PaymentCard,
    capture_payment,
    flag_payment_overdue,
    settle_payment,
)
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.models.stored_exception import StoredException
from external.dynamodb.adapters.exception_dynamodb_adapter import ExceptionDynamoDbAdapter
from external.dynamodb.adapters.items import from_exception
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from tests.contention import ContendedClient
from tests.faults import FaultyClient, client_error

pytestmark = pytest.mark.db

SECTIONS = [f"OPEN#{n:02}" for n in range(16)]


def exception_with(ids: int, window_id: str = "w1") -> ReconciliationException:
    evidence = tuple(Evidence(window_id, f"e{n:05}".ljust(128, "x")) for n in range(ids))
    return ReconciliationException(window_id, ExceptionReason.DUPLICATE_ROW, evidence)


def section_of(exception: ReconciliationException) -> str:
    section: str = from_exception(exception)[-1]["open_section"]["S"]
    return section


def client_that_records(reads: list[tuple[str, Any]]) -> DynamoDBClient:
    """A client that adds the name and the parameters of each of its calls."""

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        reads.append((model.name, params))

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    return client


@pytest.mark.parametrize("ids", [2, 2001])
def test_only_the_main_item_of_an_open_exception_without_a_case_is_in_the_index(
    client: DynamoDBClient, table_name: str, ids: int
) -> None:
    ledger = LedgerDynamoDbAdapter(client, table_name)
    exceptions = ExceptionDynamoDbAdapter(client, table_name)
    exception = exception_with(ids)
    id = exception.exception_id

    def stored() -> tuple[Any, list[Any]]:
        """The main item, and the extra ones."""
        items = {item["sk"]["S"]: item for item in client.scan(TableName=table_name)["Items"]}
        return items.pop("EXC"), list(items.values())

    ledger.open_exception(exception)
    opened, extras = stored()
    section = {"open_section": {"S": section_of(exception)}}
    content = {name: value for name, value in opened.items() if name not in section}
    assert opened == {**content, **section}
    assert set(content) - {"extra_items"} == {"pk", "sk", "window_id", "reason", "evidence"}
    assert [set(item) for item in extras] == [{"pk", "sk", "evidence"}] * (ids // 1000)

    assert exceptions.assign_exception_to_case(id, 7)
    assert stored() == ({**content, "case": {"N": "7"}}, extras)
    exceptions.release_exception_from_case(id, 7)
    assert stored() == (opened, extras)
    assert exceptions.assign_exception_to_case(id, 7)
    ledger.close_exception(ExceptionClosing(exception, Evidence("w2", "c2")))
    closed_by = {"M": {"window_id": {"S": "w2"}, "event_id": {"S": "c2"}}}
    assert stored() == ({**content, "closed_by": closed_by}, extras)


def test_the_index_is_read_past_the_first_page_and_only_as_it_is_asked_for(
    client: DynamoDBClient, table_name: str
) -> None:
    # More than 1 MB, where a page ends, and all in the first section.
    named = (exception_with(1, f"{n:05}".ljust(1900, "w")) for n in count())
    in_first = list(islice((e for e in named if section_of(e) == SECTIONS[0]), 600))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(LedgerDynamoDbAdapter(client, table_name).open_exception, in_first))
    calls: list[tuple[str, Any]] = []
    exceptions = ExceptionDynamoDbAdapter(client_that_records(calls), table_name)

    unassigned = exceptions.list_unassigned_exception_ids()
    found = [next(unassigned)]
    assert len(calls) == 1
    # Each leaves the index, also the last one of a page, after which the next page starts.
    marks = ExceptionDynamoDbAdapter(client, table_name)
    assert marks.assign_exception_to_case(found[0], 7)
    for id in unassigned:
        assert marks.assign_exception_to_case(id, 7)
        found.append(id)

    assert sorted(found) == sorted(e.exception_id for e in in_first)
    read = [params["ExpressionAttributeValues"][":section"]["S"] for _, params in calls]
    assert read.count(SECTIONS[0]) > 1
    assert list(dict.fromkeys(read)) == SECTIONS
    assert [*exceptions.list_unassigned_exception_ids()] == []


def test_exceptions_that_are_too_large_for_one_response_are_all_read(
    client: DynamoDBClient, table_name: str
) -> None:
    # About 19 MB. Like AWS, DynamoDB Local answers with 16 MB at most.
    large = {
        e.exception_id: e for e in (exception_with(1000, f"{n}".ljust(128, "w")) for n in range(65))
    }
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(LedgerDynamoDbAdapter(client, table_name).open_exception, large.values()))
    sleeps: list[float] = []
    exceptions = ExceptionDynamoDbAdapter(client, table_name, sleep=sleeps.append)
    assert exceptions.list_exceptions_by_id(large) == {
        id: StoredException(e, None, None) for id, e in large.items()
    }
    assert len(sleeps) == 1


def test_exceptions_are_read_consistently_and_without_their_extra_items(
    client: DynamoDBClient, table_name: str
) -> None:
    exception = exception_with(3000)
    LedgerDynamoDbAdapter(client, table_name).open_exception(exception)
    calls: list[tuple[str, Any]] = []

    ExceptionDynamoDbAdapter(client_that_records(calls), table_name).list_exceptions_by_id(
        [exception.exception_id]
    )

    # DynamoDB Local always returns the latest data, so the request is checked instead.
    main = {"pk": {"S": f"EXC#{exception.exception_id}"}, "sk": {"S": "EXC"}}
    [(name, params)] = calls
    request = params["RequestItems"][table_name]
    assert (name, [*request["Keys"]], request["ConsistentRead"]) == ("BatchGetItem", [main], True)


@pytest.mark.parametrize("held", ["assign", "release"])
def test_a_mark_is_tried_again_while_a_transaction_holds_the_exception(
    client: DynamoDBClient, table_name: str, held: str
) -> None:
    exception = exception_with(1)
    id = exception.exception_id
    LedgerDynamoDbAdapter(client, table_name).open_exception(exception)
    exceptions = ExceptionDynamoDbAdapter(client, table_name)
    conflict = client_error("TransactionCanceledException", ["TransactionConflict"])
    faulty, sleeps = FaultyClient(client, [conflict] * 2), list[float]()
    contended = ExceptionDynamoDbAdapter(
        cast(DynamoDBClient, faulty), table_name, sleep=sleeps.append
    )

    if held == "assign":
        assert contended.assign_exception_to_case(id, 7)
        assert [*exceptions.list_unassigned_exception_ids()] == []
    else:
        assert exceptions.assign_exception_to_case(id, 7)
        contended.release_exception_from_case(id, 7)
        assert [*exceptions.list_unassigned_exception_ids()] == [id]
    assert (faulty.calls, len(sleeps)) == (3, 2)


def test_marks_that_race_with_a_change_leave_the_exception_closed(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    ledger = LedgerDynamoDbAdapter(cast(DynamoDBClient, contended), table_name)
    exceptions = ExceptionDynamoDbAdapter(cast(DynamoDBClient, contended), table_name)
    sale = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    row = SettlementRow("r1", "w9", make_ref(1), 1000, 30, 970, "USD")
    captured = capture_payment(PaymentCard(make_ref(1)), sale, date(2027, 1, 1), has_rows=False)
    overdue = flag_payment_overdue(captured.after)
    assert ledger.apply_payment_change(captured)
    assert ledger.apply_payment_change(overdue)
    exception = build_missing_in_settlement_exception(sale)
    id = exception.exception_id
    start = Barrier(9)

    def at_once(write: Callable[[], object]) -> object:
        start.wait()
        return write()

    def mark(case: int) -> None:
        for _ in range(3):
            exceptions.assign_exception_to_case(id, case)
            exceptions.release_exception_from_case(id, case)

    with ThreadPoolExecutor(9) as pool:
        marks = [pool.submit(at_once, partial(mark, case)) for case in range(1, 9)]
        paid = settle_payment(overdue.after, PaymentMatch(sale, row))
        assert pool.submit(at_once, lambda: ledger.apply_payment_change(paid)).result() is True
        for marked in marks:
            marked.result()

    assert contended.conflicts > 0
    closed = StoredException(exception, None, row.evidence)
    assert exceptions.list_exceptions_by_id([id]) == {id: closed}
    assert [*exceptions.list_unassigned_exception_ids()] == []
    assert ledger.list_closed_exceptions() == [ExceptionClosing(exception, row.evidence)]
