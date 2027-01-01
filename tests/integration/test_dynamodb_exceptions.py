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

from adapters.dynamodb.client import make_client
from adapters.dynamodb.exceptions import DynamoExceptions
from adapters.dynamodb.items import from_exception
from adapters.dynamodb.ledger import DynamoLedger
from application.ports import StoredException
from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.matching import Match, ReasonCode, ReconException, missing_in_settlement
from domain.payments import Card, Closing, capture_payment, flag_overdue, settle
from domain.refs import make_ref
from tests.contention import ContendedClient
from tests.faults import FaultyClient, client_error

pytestmark = pytest.mark.db

SECTIONS = [f"OPEN#{n:02}" for n in range(16)]


def exception_with(ids: int, window_id: str = "w1") -> ReconException:
    evidence = tuple(Evidence(window_id, f"e{n:05}".ljust(128, "x")) for n in range(ids))
    return ReconException(window_id, ReasonCode.DUPLICATE_ROW, evidence)


def section_of(exception: ReconException) -> str:
    section: str = from_exception(exception)[-1]["open_section"]["S"]
    return section


def client_that_records(reads: list[tuple[str, Any]]) -> DynamoDBClient:
    """A client that adds the name and the parameters of each of its calls."""

    def record(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        reads.append((model.name, params))

    client = make_client()
    client.meta.events.register("before-parameter-build.dynamodb", record)
    return client


@pytest.mark.parametrize("ids", [2, 2001])
def test_only_the_main_item_of_an_open_exception_without_a_case_is_in_the_index(
    client: DynamoDBClient, table_name: str, ids: int
) -> None:
    ledger = DynamoLedger(client, table_name)
    exceptions = DynamoExceptions(client, table_name)
    exception = exception_with(ids)
    id = exception.exception_id

    def stored() -> tuple[Any, list[Any]]:
        """The main item, and the extra ones."""
        items = {item["sk"]["S"]: item for item in client.scan(TableName=table_name)["Items"]}
        return items.pop("EXC"), list(items.values())

    ledger.open(exception)
    opened, extras = stored()
    section = {"open_section": {"S": section_of(exception)}}
    content = {name: value for name, value in opened.items() if name not in section}
    assert opened == {**content, **section}
    assert set(content) - {"extra_items"} == {"pk", "sk", "window_id", "reason", "evidence"}
    assert [set(item) for item in extras] == [{"pk", "sk", "evidence"}] * (ids // 1000)

    assert exceptions.assign(id, 7)
    assert stored() == ({**content, "case": {"N": "7"}}, extras)
    exceptions.release(id, 7)
    assert stored() == (opened, extras)
    assert exceptions.assign(id, 7)
    ledger.close(Closing(exception, Evidence("w2", "c2")))
    closed_by = {"M": {"window_id": {"S": "w2"}, "event_id": {"S": "c2"}}}
    assert stored() == ({**content, "closed_by": closed_by}, extras)


def test_the_exceptions_of_one_window_are_spread_over_all_sections() -> None:
    row = Evidence("w1", "r")
    exceptions = (
        ReconException("w1", ReasonCode.MISSING_IN_LEDGER, (row, Evidence("w1", str(n))))
        for n in range(1000)
    )
    assert sorted(set(map(section_of, exceptions))) == SECTIONS


def test_the_index_is_read_past_the_first_page_and_only_as_it_is_asked_for(
    client: DynamoDBClient, table_name: str
) -> None:
    # More than 1 MB, where a page ends, and all in the first section.
    named = (exception_with(1, f"{n:05}".ljust(1900, "w")) for n in count())
    in_first = list(islice((e for e in named if section_of(e) == SECTIONS[0]), 600))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(DynamoLedger(client, table_name).open, in_first))
    calls: list[tuple[str, Any]] = []
    exceptions = DynamoExceptions(client_that_records(calls), table_name)

    unassigned = exceptions.unassigned()
    found = [next(unassigned)]
    assert len(calls) == 1
    # Each leaves the index, also the last one of a page, after which the next page starts.
    marks = DynamoExceptions(client, table_name)
    assert marks.assign(found[0], 7)
    for id in unassigned:
        assert marks.assign(id, 7)
        found.append(id)

    assert sorted(found) == sorted(e.exception_id for e in in_first)
    read = [params["ExpressionAttributeValues"][":section"]["S"] for _, params in calls]
    assert read.count(SECTIONS[0]) > 1
    assert list(dict.fromkeys(read)) == SECTIONS
    assert [*exceptions.unassigned()] == []


def test_exceptions_that_are_too_large_for_one_response_are_all_read(
    client: DynamoDBClient, table_name: str
) -> None:
    # About 19 MB. Like AWS, DynamoDB Local answers with 16 MB at most.
    large = {
        e.exception_id: e for e in (exception_with(1000, f"{n}".ljust(128, "w")) for n in range(65))
    }
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(DynamoLedger(client, table_name).open, large.values()))
    sleeps: list[float] = []
    exceptions = DynamoExceptions(client, table_name, sleep=sleeps.append)
    assert exceptions.exceptions_of(large) == {
        id: StoredException(e, None, None) for id, e in large.items()
    }
    assert len(sleeps) == 1


def test_exceptions_are_read_consistently_and_without_their_extra_items(
    client: DynamoDBClient, table_name: str
) -> None:
    exception = exception_with(3000)
    DynamoLedger(client, table_name).open(exception)
    calls: list[tuple[str, Any]] = []

    DynamoExceptions(client_that_records(calls), table_name).exceptions_of([exception.exception_id])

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
    DynamoLedger(client, table_name).open(exception)
    exceptions = DynamoExceptions(client, table_name)
    conflict = client_error("TransactionCanceledException", ["TransactionConflict"])
    faulty, sleeps = FaultyClient(client, [conflict] * 2), list[float]()
    contended = DynamoExceptions(cast(DynamoDBClient, faulty), table_name, sleep=sleeps.append)

    if held == "assign":
        assert contended.assign(id, 7)
        assert [*exceptions.unassigned()] == []
    else:
        assert exceptions.assign(id, 7)
        contended.release(id, 7)
        assert [*exceptions.unassigned()] == [id]
    assert (faulty.calls, len(sleeps)) == (3, 2)


def test_marks_that_race_with_a_change_leave_the_exception_closed(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    ledger = DynamoLedger(cast(DynamoDBClient, contended), table_name)
    exceptions = DynamoExceptions(cast(DynamoDBClient, contended), table_name)
    sale = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
    row = SettlementRow("r1", "w9", make_ref(1), 1000, 30, 970, "USD")
    captured = capture_payment(Card(make_ref(1)), sale, date(2027, 1, 1), has_rows=False)
    overdue = flag_overdue(captured.after)
    assert ledger.apply(captured)
    assert ledger.apply(overdue)
    exception = missing_in_settlement(sale)
    id = exception.exception_id
    start = Barrier(9)

    def at_once(write: Callable[[], object]) -> object:
        start.wait()
        return write()

    def mark(case: int) -> None:
        for _ in range(3):
            exceptions.assign(id, case)
            exceptions.release(id, case)

    with ThreadPoolExecutor(9) as pool:
        marks = [pool.submit(at_once, partial(mark, case)) for case in range(1, 9)]
        paid = settle(overdue.after, Match(sale, row))
        assert pool.submit(at_once, lambda: ledger.apply(paid)).result() is True
        for marked in marks:
            marked.result()

    assert contended.conflicts > 0
    closed = StoredException(exception, None, row.evidence)
    assert exceptions.exceptions_of([id]) == {id: closed}
    assert [*exceptions.unassigned()] == []
    assert ledger.closed_exceptions() == [Closing(exception, row.evidence)]
