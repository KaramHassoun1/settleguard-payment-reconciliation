"""Many writers at once still give the ledger of a quiet run.

DynamoDB Local never reports a conflict by itself, so the writers compete through ContendedClient.
"""

import random
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from threading import Barrier, Event, Lock
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import DayStarted, PaymentCaptured, SettlementRow
from domain.models.events import Event as DomainEvent
from domain.models.facts import Fact
from domain.models.matching import Match, ReasonCode
from domain.models.parts import split
from domain.models.payments import Card, Change, capture_payment, settle
from domain.models.refs import make_ref
from domain.models.waiting import WAITING_DAYS, section_of
from domain.ports.ledger import LedgerReader
from domain.services.record_fact import RecordFact
from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from synthetic.generator import Dataset, generate
from tests.assembly import close_in_parts, close_window, post_facts, post_part, start_day
from tests.comparing import check_accounts, result_of
from tests.contention import ContendedClient
from tests.fakes import (
    WINDOW_DATE,
    InMemoryFactStore,
    InMemoryLedger,
    RecordingSender,
    digest_of,
    facts_of,
    window_of,
)
from tests.model import expected_result

WRITERS = 20


def stores_on(client: ContendedClient, table: str) -> tuple[DynamoFactStore, DynamoLedger]:
    contended = cast(DynamoDBClient, client)
    return DynamoFactStore(contended, table), DynamoLedger(contended, table)


def digest_of_a_quiet_run(data: Dataset) -> str:
    facts, ledger = InMemoryFactStore(), InMemoryLedger()
    for fact in facts_of(data):
        assert RecordFact(facts)(fact)
    assert close_window(facts, ledger, workers=1)(data.close)
    return digest_of(ledger)


@pytest.mark.db
def test_twenty_writers_on_one_window_give_the_ledger_of_a_quiet_run(
    client: DynamoDBClient, table_name: str
) -> None:
    data = generate(6, 300)
    contended = ContendedClient(client)
    facts, ledger = stores_on(contended, table_name)

    with ThreadPoolExecutor(WRITERS) as pool:
        assert all(pool.map(RecordFact(facts), facts_of(data)))
    assert contended.conflicts > 0
    assert close_window(facts, ledger)(data.close)

    assert digest_of(ledger) == digest_of_a_quiet_run(data)


@pytest.mark.db
def test_a_window_closes_while_its_facts_are_redelivered_without_a_pause(
    client: DynamoDBClient, table_name: str
) -> None:
    data = generate(7, 100)
    facts, ledger = stores_on(ContendedClient(client), table_name)
    stored = facts_of(data)
    with ThreadPoolExecutor(WRITERS) as pool:
        assert all(pool.map(RecordFact(facts), stored))
    start, stop = Barrier(WRITERS), Event()

    def redeliver(seed: int) -> int:
        """Returns how many facts were taken for new ones."""
        rng = random.Random(seed)
        start.wait()
        new = 0
        while not stop.is_set():
            new += RecordFact(facts)(rng.choice(stored))
        return new

    def close() -> bool:
        start.wait()
        return close_window(facts, ledger)(data.close)

    with ThreadPoolExecutor(WRITERS) as pool:
        redeliveries = [pool.submit(redeliver, seed) for seed in range(WRITERS - 1)]
        try:
            assert pool.submit(close).result(timeout=15)
        finally:
            stop.set()
        assert [redelivery.result() for redelivery in redeliveries] == [0] * (WRITERS - 1)

    assert digest_of(ledger) == digest_of_a_quiet_run(data)


@pytest.mark.db
def test_two_workers_that_post_the_same_part_at_once_give_the_ledger_of_a_quiet_run(
    client: DynamoDBClient, table_name: str
) -> None:
    data = generate(8, 100)
    contended = ContendedClient(client)
    facts, ledger = stores_on(contended, table_name)
    with ThreadPoolExecutor(WRITERS) as pool:
        assert all(pool.map(RecordFact(facts), facts_of(data)))
    assert close_in_parts(facts, RecordingSender())(data.close)
    [part] = split(data.close)
    contended.conflicts = 0
    start = Barrier(2)

    def post() -> None:
        start.wait()
        post_part(facts, ledger)(part)

    with ThreadPoolExecutor(2) as pool:
        for posting in [pool.submit(post) for _ in range(2)]:
            posting.result()

    assert contended.conflicts > 0
    assert facts.posted_parts("w1") == {part}
    assert digest_of(ledger) == digest_of_a_quiet_run(data)


@pytest.mark.db
def test_racing_settlements_with_different_entry_ids_settle_once(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    _, ledger = stores_on(contended, table_name)
    ref = make_ref(1)
    sale = PaymentCaptured("c1", "w1", ref, 1000, "USD", 30)
    row = SettlementRow("r1", "w1", ref, 1000, 30, 970, "USD")
    capture = capture_payment(Card(ref), sale, WINDOW_DATE, has_rows=True)
    assert ledger.apply(capture)
    change = settle(capture.after, Match(sale, row))
    assert change.entry is not None
    entry, start = change.entry, Barrier(8)

    def race(number: int) -> bool:
        another = replace(change, entry=replace(entry, entry_id=f"settle:{number}"))
        start.wait()
        return ledger.apply(another)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(race, range(8)))

    assert results.count(True) == 1
    assert results.count(False) == 7
    assert contended.conflicts > 0
    assert sorted(entry.kind for entry in ledger.entries()) == ["capture", "settlement"]
    assert ledger.payment_statuses() == {ref: "SETTLED"}


# Late payments: two workers meet at the cards of the same payments.

# Of each of the two workers, which post several payments at the same time, as they do by default.
THREADS = 8
SALES = [PaymentCaptured(f"c{n}", "w1", make_ref(n), 1000, "USD", 30) for n in range(1, 101)]
PAYOUTS = [
    SettlementRow(f"r{n}", "w2", sale.payment_ref, 1000, 30, 970, "USD")
    for n, sale in enumerate(SALES, start=1)
]
SALE_DATE, PAYOUT_DATE = WINDOW_DATE, WINDOW_DATE + timedelta(days=2)


class MeetingLedger(DynamoLedger):
    """The first two changes of each card wait for each other. Each of two workers brings one, so
    both write a card as they have read it at the same moment, for every payment, and not only where
    their threads happen to cross.
    """

    def __init__(self, client: ContendedClient, table: str) -> None:
        super().__init__(cast(DynamoDBClient, client), table)
        self._lock = Lock()
        self._changes: Counter[str] = Counter()
        self._meetings: dict[str, Barrier] = {}

    def apply(self, change: Change) -> bool:
        payment_ref = change.before.payment_ref
        with self._lock:
            self._changes[payment_ref] += 1
            first_two = self._changes[payment_ref] <= 2
            # With a timeout, so that a worker that never comes fails the test.
            meeting = self._meetings.setdefault(payment_ref, Barrier(2, timeout=5))
        if first_two:
            meeting.wait()
        return super().apply(change)


def at_once(*workers: Callable[[], None]) -> None:
    """Run each on a thread of its own, all from the same moment."""
    start = Barrier(len(workers))

    def work(worker: Callable[[], None]) -> None:
        start.wait()
        worker()

    with ThreadPoolExecutor(len(workers)) as pool:
        list(pool.map(work, workers))


def posting(ledger: DynamoLedger, facts: Sequence[Fact], window_date: date) -> Callable[[], None]:
    captures = [fact for fact in facts if isinstance(fact, PaymentCaptured)]
    rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
    return lambda: post_facts(ledger, THREADS)(captures, rows, window_date)


def check_late_payments(ledger: LedgerReader, events: Sequence[DomainEvent]) -> None:
    """The ledger is what the model says, and every payment is settled and accounted for."""
    check_accounts(ledger)
    assert result_of(ledger, events) == expected_result(events)
    assert ledger.payment_statuses() == {sale.payment_ref: "SETTLED" for sale in SALES}
    assert ledger.waiting() == set()


@pytest.mark.db
def test_a_sale_and_its_payout_posted_at_the_same_moment(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    ledger = MeetingLedger(contended, table_name)

    at_once(posting(ledger, SALES, SALE_DATE), posting(ledger, PAYOUTS, PAYOUT_DATE))

    assert contended.conflicts > 0
    events = [*window_of("w1", SALE_DATE, SALES), *window_of("w2", PAYOUT_DATE, PAYOUTS)]
    check_late_payments(ledger, events)
    # Those for rows that came first are closed.
    assert ledger.exceptions() == []


@pytest.mark.db
def test_two_payouts_race_for_each_payment(client: DynamoDBClient, table_name: str) -> None:
    contended = ContendedClient(client)
    _, ledger = stores_on(contended, table_name)
    again = [replace(row, window_id="w3") for row in PAYOUTS]
    posting(ledger, SALES, SALE_DATE)()
    contended.conflicts = 0
    ledger = MeetingLedger(contended, table_name)

    at_once(posting(ledger, PAYOUTS, PAYOUT_DATE), posting(ledger, again, PAYOUT_DATE))

    assert contended.conflicts > 0
    events = [
        *window_of("w1", SALE_DATE, SALES),
        *window_of("w2", PAYOUT_DATE, PAYOUTS),
        *window_of("w3", PAYOUT_DATE, again),
    ]
    check_late_payments(ledger, events)
    kinds = Counter(entry.kind for entry in ledger.entries())
    assert kinds == {"capture": 100, "settlement": 100}
    reasons = Counter(e.reason for e in ledger.exceptions())
    assert reasons == {ReasonCode.DUPLICATE_ROW: 100}


@pytest.mark.db
def test_a_day_message_runs_while_its_payments_are_settled(
    client: DynamoDBClient, table_name: str
) -> None:
    contended = ContendedClient(client)
    _, ledger = stores_on(contended, table_name)
    calendar = DynamoCalendar(cast(DynamoDBClient, contended), table_name)
    posting(ledger, SALES, SALE_DATE)()
    contended.conflicts = 0
    ledger = MeetingLedger(contended, table_name)
    day = DayStarted(SALE_DATE + timedelta(days=WAITING_DAYS))
    # In the order in which the day message goes through the list, or each worker would wait for
    # a payment that the other has not reached.
    in_list_order = sorted(PAYOUTS, key=lambda row: (section_of(row.payment_ref), row.payment_ref))

    at_once(
        lambda: start_day(ledger, calendar, THREADS)(day),
        posting(ledger, in_list_order, PAYOUT_DATE),
    )

    assert contended.conflicts > 0
    events = [*window_of("w1", SALE_DATE, SALES), *window_of("w2", PAYOUT_DATE, PAYOUTS), day]
    check_late_payments(ledger, events)
    # Also of those that were flagged before their row came.
    assert ledger.exceptions() == []


class DuringEachTransaction:
    """Stands in for DynamoDB, and calls `action` while a transaction is in progress."""

    def __init__(self, action: Callable[[], None]) -> None:
        self._action = action

    def transact_write_items(self, **_: Any) -> None:
        self._action()

    def put_item(self, **_: Any) -> None: ...

    update_item = delete_item = put_item


def test_the_imitation_refuses_what_shares_an_item_with_a_transaction() -> None:
    def key(name: str) -> Any:
        return {"pk": {"S": name}, "sk": {"S": "x"}}

    def check(name: str) -> Any:
        return {"ConditionCheck": {"TableName": "t", "Key": key(name)}}

    def put(name: str) -> Any:
        return {"Put": {"TableName": "t", "Item": {**key(name), "n": {"N": "1"}}}}

    def write_each_way(name: str) -> list[str]:
        """The errors of the three kinds of single write."""
        errors = []
        for write, item in (
            (contended.put_item, {"Item": key(name)}),
            (contended.update_item, {"Key": key(name)}),
            (contended.delete_item, {"Key": key(name)}),
        ):
            try:
                write(TableName="t", **item)
            except ClientError as error:
                errors.append(error.response["Error"]["Code"])
        return errors

    def compete() -> None:
        with pytest.raises(ClientError) as raised:
            contended.transact_write_items(TransactItems=[put("free"), check("a"), put("b")])
        response: Any = raised.value.response
        assert response["Error"]["Code"] == "TransactionCanceledException"
        reasons = [reason["Code"] for reason in response["CancellationReasons"]]
        assert reasons == ["None", "TransactionConflict", "TransactionConflict"]
        for held in ("a", "b"):
            assert write_each_way(held) == ["TransactionConflictException"] * 3
        assert write_each_way("free") == []
        competed.append(True)

    competed: list[bool] = []
    contended = ContendedClient(cast(DynamoDBClient, DuringEachTransaction(compete)))
    # The second one shows that the first has let go of its items.
    for expected_conflicts in (1, 2):
        contended.transact_write_items(TransactItems=[put("a"), check("b")])
        assert contended.conflicts == expected_conflicts
    assert len(competed) == 2
    assert write_each_way("a") == []
