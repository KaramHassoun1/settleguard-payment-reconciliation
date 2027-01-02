"""The window use cases on DynamoDB, and what only its fact store can get wrong."""

import random
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier
from typing import Any, cast

import pytest
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.errors import (
    FactConflictError,
    FactTooLateError,
    PostingConflictError,
    WindowOverflowError,
)
from domain.models.events import (
    MAX_AMOUNT_MINOR,
    MAX_ID_BYTES,
    MAX_REF_BYTES,
    DayStartedEvent,
    Event,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.fact import Fact, FactAddResult
from domain.models.journal_entry import build_capture_entry, build_settlement_entry
from domain.models.message_codec import event_to_json, part_from_json
from domain.models.payment_card import ExceptionClosing
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.models.window_part import WindowPart
from domain.ports.calendar_port import CalendarPort
from domain.services.fact_recording_service import FactRecordingService
from domain.services.queue_draining_service import QueueDrainReport
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.items import from_entry
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from synthetic.generator import Dataset, generate
from tests.assembly import (
    AnyFactStore,
    AnyLedger,
    build_day_start_service,
    build_fact_posting_service,
    build_queue_draining_service,
    build_window_closing_in_parts_service,
    build_window_closing_service,
    build_window_part_posting_service,
)
from tests.fakes import (
    WINDOW_DATE,
    CalendarInMemoryAdapter,
    FactInMemoryAdapter,
    LedgerInMemoryAdapter,
    MessageInMemoryAdapter,
    MessageQueueInMemoryAdapter,
    contents,
    digest_of,
    facts_of,
    stored,
)
from tests.faults import FaultyClient, cancelled

pytestmark = pytest.mark.db


def reconcile(facts: AnyFactStore, ledger: AnyLedger, data: Dataset) -> str:
    for fact in facts_of(data):
        assert FactRecordingService(facts).record_fact(fact)
    assert build_window_closing_service(facts, ledger).close_window(data.close)
    return digest_of(ledger)


def test_dynamodb_and_memory_give_the_same_ledger(client: DynamoDBClient, table_name: str) -> None:
    data = generate(1, 100)
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    digest = reconcile(facts, ledger, data)
    assert set(ledger.list_open_exceptions()) == data.answer_key
    assert digest == reconcile(FactInMemoryAdapter(), LedgerInMemoryAdapter(), data)

    assert build_window_closing_service(facts, ledger).close_window(data.close)
    assert digest_of(ledger) == digest


def test_messages_at_every_limit_are_stored_posted_and_read_back(
    client: DynamoDBClient, table_name: str
) -> None:
    def longest_id(first: str) -> str:
        return first.ljust(MAX_ID_BYTES, "x")

    window, most = longest_id("w"), MAX_AMOUNT_MINOR
    capture = PaymentCapturedEvent(longest_id("c"), window, make_ref(1), most, "JPY", 1)
    row = SettlementRow(longest_id("r"), window, make_ref(1), most, 1, most - 1, "JPY")
    unknown = SettlementRow(
        longest_id("u"), window, "?" * MAX_REF_BYTES, -most, -most, -most, "JPY"
    )
    close = WindowClosedEvent(longest_id("x"), window, 1, 2, WINDOW_DATE)
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    queue = MessageQueueInMemoryAdapter()
    events: list[Event] = [capture, row, unknown, close]
    queue.send(map(event_to_json, events))

    assert build_queue_draining_service(queue, facts, ledger).drain_queue() == QueueDrainReport(
        processed=4, dead_lettered=0, waiting=0
    )

    captures, rows = facts.list_facts_for_window(window)
    assert (captures, set(rows)) == ([capture], {row, unknown})
    assert facts.find_window_closed_event(window) == close
    entries = sorted(ledger.list_entries(), key=lambda entry: entry.kind)
    assert entries == [
        build_capture_entry(capture),
        build_settlement_entry(PaymentMatch(capture, row)),
    ]
    garbled = ReconciliationException(
        window, ExceptionReason.GARBLED_REFERENCE, (unknown.evidence,)
    )
    assert ledger.list_open_exceptions() == [garbled]


def test_a_payment_captured_in_two_windows_is_an_exception_in_the_second(
    client: DynamoDBClient, table_name: str
) -> None:
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    first = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    second = replace(first, event_id="c2", window_id="w2")
    FactRecordingService(facts).record_fact(first)
    FactRecordingService(facts).record_fact(second)
    assert build_window_closing_service(facts, ledger).close_window(
        WindowClosedEvent("x1", "w1", 1, 0, WINDOW_DATE)
    )
    assert build_window_closing_service(facts, ledger).close_window(
        WindowClosedEvent("x2", "w2", 1, 0, WINDOW_DATE)
    )
    assert ledger.list_entries() == [build_capture_entry(first)]
    evidence = (first.evidence, second.evidence)
    assert ledger.list_open_exceptions() == [
        ReconciliationException("w2", ExceptionReason.DUPLICATE_CAPTURE, evidence)
    ]


def test_an_entry_without_its_card_is_a_conflict_and_nothing_is_written(
    client: DynamoDBClient, table_name: str
) -> None:
    # Both are always written together, so such a table is damaged.
    capture = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    client.put_item(TableName=table_name, Item=from_entry(build_capture_entry(capture)))
    ledger = LedgerDynamoDbAdapter(client, table_name)
    before = contents(ledger)
    with pytest.raises(PostingConflictError, match=capture.payment_ref):
        build_fact_posting_service(ledger).post_facts([capture], [], WINDOW_DATE)
    assert contents(ledger) == before
    assert (ledger.list_entries(), ledger.list_payment_cards()) == (
        [build_capture_entry(capture)],
        [],
    )


def test_late_payments_give_the_same_ledger_on_dynamodb_and_in_memory(
    client: DynamoDBClient, table_name: str
) -> None:
    """Sales in one window, and what comes for them in windows before and after it."""

    def sale(number: int) -> PaymentCapturedEvent:
        return PaymentCapturedEvent(f"c{number}", "w2", make_ref(number), 1000, "USD", 30)

    def paid(number: int, window_id: str, gross: int = 1000) -> SettlementRow:
        ref = make_ref(number)
        return SettlementRow(f"r{number}", window_id, ref, gross, 30, gross - 30, "USD")

    windows: list[list[Fact]] = [
        # Before the sales: a correct row, a wrong one, and one whose sale never comes.
        [paid(1, "w1"), paid(2, "w1", gross=900), paid(9, "w1")],
        [sale(number) for number in range(1, 7)],
        # After them. Payment 1 is paid twice, 2 and 3 correctly, 4 wrongly, and 5 and 6 not at all.
        [paid(1, "w3"), paid(2, "w3"), paid(3, "w3"), paid(4, "w3", gross=900)],
    ]
    in_memory = LedgerInMemoryAdapter()
    ledger = LedgerDynamoDbAdapter(client, table_name)
    for repeated in (False, True):
        for facts in windows:
            captures = [fact for fact in facts if isinstance(fact, PaymentCapturedEvent)]
            rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
            build_fact_posting_service(ledger).post_facts(captures, rows, WINDOW_DATE)
            if not repeated:
                build_fact_posting_service(in_memory).post_facts(captures, rows, WINDOW_DATE)

    assert contents(ledger) == contents(in_memory)
    settled = {ref for ref, status in ledger.list_payment_statuses().items() if status == "SETTLED"}
    assert settled == {make_ref(number) for number in (1, 2, 3)}
    assert ledger.list_waiting_payments() == {(WINDOW_DATE, make_ref(number)) for number in (5, 6)}
    assert Counter(e.reason for e in ledger.list_open_exceptions()) == {
        ExceptionReason.AMOUNT_MISMATCH: 2,
        ExceptionReason.DUPLICATE_ROW: 1,
        ExceptionReason.MISSING_IN_LEDGER: 1,
    }
    assert len(ledger.list_closed_exceptions()) == 2


def test_days_flag_the_same_payments_on_dynamodb_and_in_memory(
    client: DynamoDBClient, table_name: str
) -> None:
    def sale(number: int, window_id: str) -> PaymentCapturedEvent:
        return PaymentCapturedEvent(f"c{number}", window_id, make_ref(number), 1000, "USD", 30)

    in_time = [sale(number, "w1") for number in range(40)]
    a_day_later = [sale(number, "w2") for number in range(40, 60)]
    uploaded_late = [sale(number, "w3") for number in range(60, 100)]
    payout = SettlementRow("r1", "w4", make_ref(0), 1000, 30, 970, "USD")

    def run(ledger: AnyLedger, calendar: CalendarPort) -> None:
        def post(facts: list[PaymentCapturedEvent], rows: list[SettlementRow], day: date) -> None:
            build_fact_posting_service(ledger, calendar=calendar).post_facts(facts, rows, day)

        def start(day: date) -> None:
            build_day_start_service(ledger, calendar).start_day(DayStartedEvent(day))

        post(in_time, [], date(2027, 1, 1))
        post(a_day_later, [], date(2027, 1, 2))
        start(date(2027, 1, 7))
        assert ledger.list_open_exceptions() == []
        # Twice, and with an older one between.
        for day in (8, 7, 8):
            start(date(2027, 1, day))
        post(uploaded_late, [], date(2026, 12, 20))
        post([], [payout], date(2027, 1, 9))

    ledger, calendar = (
        LedgerDynamoDbAdapter(client, table_name),
        CalendarDynamoDbAdapter(client, table_name),
    )
    in_memory = LedgerInMemoryAdapter()
    run(ledger, calendar)
    run(in_memory, CalendarInMemoryAdapter())

    assert contents(ledger) == contents(in_memory)
    assert calendar.find_latest_day() == date(2027, 1, 8)
    paid, *unpaid = in_time
    assert set(ledger.list_open_exceptions()) == {
        build_missing_in_settlement_exception(capture) for capture in (*unpaid, *uploaded_late)
    }
    assert ledger.list_closed_exceptions() == [
        ExceptionClosing(build_missing_in_settlement_exception(paid), payout.evidence)
    ]
    assert ledger.list_waiting_payments() == {
        (date(2027, 1, 2), c.payment_ref) for c in a_day_later
    }


def test_thousands_of_rows_that_share_a_reference_are_posted_in_parts(
    client: DynamoDBClient, table_name: str
) -> None:
    shared = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    other = PaymentCapturedEvent("c2", "w1", make_ref(2), 1000, "USD", 30)
    rows = [
        SettlementRow(f"r{n:04}".ljust(MAX_ID_BYTES, "x"), "w1", shared.payment_ref, n, 0, n, "USD")
        for n in range(5000)
    ]
    everything: list[Fact] = [shared, other, *rows]
    close = WindowClosedEvent("close", "w1", 2, len(rows), WINDOW_DATE)
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(FactRecordingService(facts).record_fact, everything))

    sender = MessageInMemoryAdapter()
    assert build_window_closing_in_parts_service(facts, sender, facts_per_part=1000).close_window(
        close
    )
    parts = [part_from_json(message.body) for message in sender.messages]
    assert len(parts) == 6
    for part in parts:
        build_window_part_posting_service(facts, ledger).post_part(part)

    in_memory = LedgerInMemoryAdapter()
    assert build_window_closing_service(stored(everything), in_memory, workers=1).close_window(
        close
    )
    assert digest_of(ledger) == digest_of(in_memory)
    assert facts.list_posted_parts("w1") == set(parts)


def client_that_reads_one_item_per_page() -> tuple[DynamoDBClient, list[tuple[str, bool]]]:
    """Also returns a list that collects each read: its name, and whether it is consistent."""
    client = build_local_dynamodb_client()
    reads: list[tuple[str, bool]] = []

    def one_item_per_page(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name in ("TransactWriteItems", "PutItem"):
            return
        # DynamoDB Local always returns the latest data, so the requests are checked instead. A
        # batch says it for each table.
        requests = params.get("RequestItems", {"": params}).values()
        consistent = all(request.get("ConsistentRead", False) for request in requests)
        reads.append((model.name, consistent))
        if model.name == "Query":
            params["Limit"] = 1

    client.meta.events.register("before-parameter-build.dynamodb", one_item_per_page)
    return client, reads


def test_fact_reads_are_consistent_and_cover_every_page(table_name: str) -> None:
    client, reads = client_that_reads_one_item_per_page()
    facts = FactDynamoDbAdapter(client, table_name)
    data = generate(1, 30)
    for fact in facts_of(data):
        facts.add_fact(fact)
    facts.find_window_closed_event("w1")
    total = len(data.captures) + len(data.rows)
    # One lookup before each fact is written, and one of the window.
    assert reads == [("GetItem", True)] * (total + 1)
    # A close counts and loads the facts of a window that is already closed.
    facts.mark_window_closed(data.close)

    reads.clear()
    assert facts.get_fact_counts("w1") == (len(data.captures), len(data.rows))
    # Every fact once, one at a time. Each of the 16 shards can end with an empty page.
    assert total <= len(reads) <= total + 16
    assert set(reads) == {("Query", True)}

    reads.clear()
    captures, rows = facts.list_facts_for_window("w1")
    assert (len(captures), set(captures)) == (len(data.captures), set(data.captures))
    assert (len(rows), set(rows)) == (len(data.rows), set(data.rows))
    assert total <= len(reads) <= total + 16
    assert set(reads) == {("Query", True)}


def test_facts_are_looked_up_consistently(table_name: str) -> None:
    client, reads = client_that_reads_one_item_per_page()
    facts = FactDynamoDbAdapter(client, table_name)
    expected = {fact.evidence: fact for fact in facts_of(generate(1, 30))}
    for fact in expected.values():
        facts.add_fact(fact)

    reads.clear()
    assert facts.list_facts_by_evidence(expected.keys()) == expected
    assert reads == [("BatchGetItem", True)]


def test_counting_receives_no_facts(table_name: str) -> None:
    client = build_local_dynamodb_client()
    received: list[int] = []

    def see(parsed: dict[str, Any], **_: Any) -> None:
        received.append(len(parsed.get("Items", [])))

    client.meta.events.register("after-call.dynamodb.Query", see)
    facts = FactDynamoDbAdapter(client, table_name)
    data = generate(1, 30)
    for fact in facts_of(data):
        facts.add_fact(fact)

    assert facts.get_fact_counts("w1") == (len(data.captures), len(data.rows))

    # One page for each shard, and nothing on any of them.
    assert received == [0] * 16


def test_part_reads_are_consistent_and_cover_every_page(table_name: str) -> None:
    client, reads = client_that_reads_one_item_per_page()
    facts = FactDynamoDbAdapter(client, table_name)
    data = generate(1, 30)
    for fact in facts_of(data):
        facts.add_fact(fact)
    parts = [WindowPart("w1", index, 3) for index in range(3)]
    for part in parts:
        facts.mark_part_posted(part)

    for part in parts:
        reads.clear()
        captures, rows = facts.list_facts_for_part(part)
        expected_captures = {c for c in data.captures if part.holds(c.payment_ref)}
        expected_rows = {r for r in data.rows if part.holds(r.payment_ref)}
        assert (len(captures), set(captures)) == (len(expected_captures), expected_captures)
        assert (len(rows), set(rows)) == (len(expected_rows), expected_rows)
        # A page is counted before it is filtered, so every fact of the window takes one read.
        assert len(reads) >= len(data.captures) + len(data.rows)
        assert set(reads) == {("Query", True)}

    reads.clear()
    assert facts.list_posted_parts("w1") == set(parts)
    assert len(reads) >= len(parts)
    assert set(reads) == {("Query", True)}


FACT = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
CLOSE = WindowClosedEvent("close", "w1", 1, 0, WINDOW_DATE)


def store_on(faulty: FaultyClient, table: str) -> FactDynamoDbAdapter:
    return FactDynamoDbAdapter(cast(DynamoDBClient, faulty), table, sleep=lambda _: None)


class ActsFirst(FaultyClient):
    """Another worker acts just before each write is sent, and so after the lookup."""

    def __init__(
        self,
        client: DynamoDBClient,
        action: Callable[[], object],
        faults: Iterable[Exception] = (),
    ) -> None:
        super().__init__(client, faults)
        self._action = action

    def transact_write_items(self, **request: Any) -> Any:
        self._action()
        return super().transact_write_items(**request)


def test_closing_writes_every_gate_in_one_transaction(table_name: str) -> None:
    transactions: list[int] = []

    def count_actions(params: dict[str, Any], **_: Any) -> None:
        transactions.append(len(params["TransactItems"]))

    client = build_local_dynamodb_client()
    client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems", count_actions)
    FactDynamoDbAdapter(client, table_name).mark_window_closed(CLOSE)

    # The window and its gates, which is as many as one transaction can hold.
    assert transactions == [100]
    for gate in range(99):
        key = {"pk": {"S": f"GATE#w1#{gate:02}"}, "sk": {"S": "GATE"}}
        assert "Item" in client.get_item(TableName=table_name, Key=key)


class EmptyTable:
    """Stands in for DynamoDB. Holds nothing, and keeps the gates of every transaction."""

    def __init__(self) -> None:
        self.gates: set[str] = set()

    def get_item(self, **_: Any) -> Any:
        return {}

    def transact_write_items(self, **request: Any) -> None:
        for action in request["TransactItems"]:
            [details] = action.values()
            partition = details.get("Key", details.get("Item"))["pk"]["S"]
            if partition.startswith("GATE#"):
                self.gates.add(partition)


def test_facts_spread_over_every_gate() -> None:
    writing, closing = EmptyTable(), EmptyTable()
    facts = FactDynamoDbAdapter(cast(DynamoDBClient, writing), "table")
    for number in range(3000):
        facts.add_fact(replace(FACT, event_id=f"c{number}"))
    FactDynamoDbAdapter(cast(DynamoDBClient, closing), "table").mark_window_closed(CLOSE)

    assert writing.gates == closing.gates == {f"GATE#w1#{gate:02}" for gate in range(99)}


@pytest.mark.parametrize("closed", [False, True])
def test_a_repeated_fact_is_answered_without_a_transaction(
    client: DynamoDBClient, table_name: str, closed: bool
) -> None:
    facts = FactDynamoDbAdapter(client, table_name)
    facts.add_fact(FACT)
    if closed:
        facts.mark_window_closed(CLOSE)
    faulty = FaultyClient(client, [])
    assert store_on(faulty, table_name).add_fact(FACT) is FactAddResult.EXISTS
    with pytest.raises(FactConflictError):
        store_on(faulty, table_name).add_fact(replace(FACT, amount_minor=1001))
    assert faulty.calls == 0


def test_a_fact_stored_between_the_lookup_and_the_write_exists(
    client: DynamoDBClient, table_name: str
) -> None:
    facts = FactDynamoDbAdapter(client, table_name)
    faulty = ActsFirst(client, lambda: facts.add_fact(FACT))
    assert store_on(faulty, table_name).add_fact(FACT) is FactAddResult.EXISTS
    assert faulty.calls == 1
    assert facts.get_fact_counts("w1") == (1, 0)


def test_other_content_stored_between_the_lookup_and_the_write_is_a_conflict(
    client: DynamoDBClient, table_name: str
) -> None:
    facts = FactDynamoDbAdapter(client, table_name)
    faulty = ActsFirst(client, lambda: facts.add_fact(FACT))
    with pytest.raises(FactConflictError):
        store_on(faulty, table_name).add_fact(replace(FACT, amount_minor=1001))
    assert faulty.calls == 1
    assert facts.list_facts_for_window("w1") == ([FACT], [])


@pytest.mark.parametrize("stored", [False, True])
def test_a_conflict_that_hides_the_state_of_a_fact_is_retried(
    client: DynamoDBClient, table_name: str, stored: bool
) -> None:
    facts = FactDynamoDbAdapter(client, table_name)

    def finish_the_window() -> None:
        if stored:
            facts.add_fact(FACT)
        facts.mark_window_closed(CLOSE)

    fault = cancelled("TransactionConflict", "ConditionalCheckFailed")
    faulty = ActsFirst(client, finish_the_window, [fault])
    expected = FactAddResult.EXISTS if stored else FactAddResult.WINDOW_CLOSED
    assert store_on(faulty, table_name).add_fact(FACT) is expected
    assert faulty.calls == 2
    assert facts.get_fact_counts("w1") == (int(stored), 0)


def test_a_fact_in_an_unknown_state_is_not_called_late(
    client: DynamoDBClient, table_name: str
) -> None:
    faulty = FaultyClient(client, [cancelled("ThrottlingError", "ConditionalCheckFailed")])
    assert store_on(faulty, table_name).add_fact(FACT) is FactAddResult.ADDED
    assert faulty.calls == 2


def test_a_close_that_competes_with_a_fact_is_retried(
    client: DynamoDBClient, table_name: str
) -> None:
    faulty = FaultyClient(client, [cancelled("None", "TransactionConflict")])
    facts = store_on(faulty, table_name)
    facts.mark_window_closed(CLOSE)
    assert faulty.calls == 2
    assert facts.find_window_closed_event("w1") == CLOSE
    assert facts.add_fact(FACT) is FactAddResult.WINDOW_CLOSED


def test_the_gate_is_checked_by_the_write_itself(client: DynamoDBClient, table_name: str) -> None:
    facts = FactDynamoDbAdapter(client, table_name)
    faulty = ActsFirst(client, lambda: facts.mark_window_closed(CLOSE))
    assert store_on(faulty, table_name).add_fact(FACT) is FactAddResult.WINDOW_CLOSED
    assert facts.get_fact_counts("w1") == (0, 0)


@pytest.mark.parametrize("seed", range(20))
def test_facts_racing_a_close_are_all_kept_or_refused(
    client: DynamoDBClient, table_name: str, seed: int
) -> None:
    """One fact too many races the close: a window either refuses one fact or overflows."""
    facts, ledger = FactDynamoDbAdapter(client, table_name), LedgerInMemoryAdapter()
    captures: list[Fact] = [
        replace(FACT, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(8)
    ]
    close = replace(CLOSE, expected_captures=len(captures) - 1)
    rng = random.Random(seed)
    # The last fact is the extra one. It arrives at about the time that the close succeeds.
    delays = [*(rng.uniform(0, 0.005) for _ in captures[1:]), rng.uniform(0.005, 0.08)]
    start = Barrier(len(captures) + 1)

    def record(fact: Fact, delay: float) -> bool:
        start.wait()
        time.sleep(delay)
        try:
            return FactRecordingService(facts).record_fact(fact)
        except FactTooLateError:
            return False

    def keep_closing() -> bool:
        start.wait()
        try:
            while not build_window_closing_service(facts, ledger, workers=1).close_window(close):
                pass
            return True
        except WindowOverflowError:
            return False

    with ThreadPoolExecutor(len(captures) + 1) as pool:
        closing = pool.submit(keep_closing)
        recorded = list(pool.map(record, captures, delays))
        completed = closing.result(timeout=15)

    accepted = {fact for fact, new in zip(captures, recorded, strict=True) if new}
    assert set(facts.list_facts_for_window("w1")[0]) == accepted
    posted = {entry.payment_ref for entry in ledger.list_entries()}
    if completed:
        assert len(accepted) == close.expected_captures
        assert posted == {fact.payment_ref for fact in accepted}
    else:
        assert accepted == set(captures)
        assert posted == set()
