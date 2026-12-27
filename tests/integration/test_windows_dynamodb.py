"""The window use cases on DynamoDB, and what only its fact store can get wrong."""

from dataclasses import replace
from typing import Any

import pytest
from botocore.model import OperationModel
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.client import make_client
from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.application.ports import FactStore, Ledger
from settleguard.application.windows import close_window, record_fact
from settleguard.domain.errors import PostingConflict
from settleguard.domain.events import PaymentCaptured, WindowClosed
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import Dataset, generate
from tests.fakes import InMemoryFactStore, InMemoryLedger, digest_of, facts_of

pytestmark = pytest.mark.db


def reconcile(facts: FactStore, ledger: Ledger, data: Dataset) -> str:
    for fact in facts_of(data):
        assert record_fact(facts, fact)
    assert close_window(facts, ledger, data.close)
    return digest_of(ledger)


def test_dynamodb_and_memory_give_the_same_ledger(client: DynamoDBClient, table_name: str) -> None:
    data = generate(1, 100)
    facts, ledger = DynamoFactStore(client, table_name), DynamoLedger(client, table_name)
    digest = reconcile(facts, ledger, data)
    assert set(ledger.exceptions()) == data.answer_key
    assert digest == reconcile(InMemoryFactStore(), InMemoryLedger(), data)

    assert close_window(facts, ledger, data.close)
    assert digest_of(ledger) == digest


def test_a_payment_captured_in_two_windows_stops_the_second(
    client: DynamoDBClient, table_name: str
) -> None:
    facts, ledger = DynamoFactStore(client, table_name), DynamoLedger(client, table_name)
    first = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
    record_fact(facts, first)
    record_fact(facts, replace(first, event_id="c2", window_id="w2"))
    assert close_window(facts, ledger, WindowClosed("x1", "w1", 1, 0))
    before = digest_of(ledger)
    with pytest.raises(PostingConflict):
        close_window(facts, ledger, WindowClosed("x2", "w2", 1, 0))
    assert digest_of(ledger) == before


def test_fact_reads_are_consistent_and_cover_every_page(table_name: str) -> None:
    client = make_client()
    reads: list[tuple[str, bool]] = []

    def one_item_per_page(params: dict[str, Any], model: OperationModel, **_: Any) -> None:
        if model.name == "PutItem":
            return
        # DynamoDB Local always returns the latest data, so the requests are checked instead.
        reads.append((model.name, params.get("ConsistentRead", False)))
        if model.name == "Query":
            params["Limit"] = 1

    client.meta.events.register("before-parameter-build.dynamodb", one_item_per_page)
    facts = DynamoFactStore(client, table_name)
    data = generate(1, 30)
    for fact in facts_of(data):
        facts.add(fact)
    facts.contains(data.rows[0])
    facts.closed_window("w1")
    assert reads == [("GetItem", True)] * 2
    reads.clear()

    assert facts.counts("w1") == (len(data.captures), len(data.rows))
    captures, rows = facts.load("w1")
    assert (len(captures), set(captures)) == (len(data.captures), set(data.captures))
    assert (len(rows), set(rows)) == (len(data.rows), set(data.rows))
    # Two reads of every fact, one fact at a time.
    assert len(reads) >= 2 * (len(data.captures) + len(data.rows))
    assert set(reads) == {("Query", True)}
