"""The functions as Lambda calls them: use cases built from the environment, once per process."""

import importlib
import json
import os
import pkgutil
import sys
from collections import Counter
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from mypy_boto3_dynamodb import DynamoDBClient
from mypy_boto3_s3 import S3Client
from mypy_boto3_sqs import SQSClient

import handlers
from domain.models.events import (
    DayStartedEvent,
    Event,
    Notice,
    PaymentCapturedEvent,
    WindowClosedEvent,
)
from domain.models.message_codec import event_to_json
from domain.models.payment_match import build_missing_in_settlement_exception
from domain.models.payment_ref import make_ref
from external.aws import client as clients
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from synthetic.generator import generate
from tests.assembly import build_window_closing_service
from tests.fakes import LedgerInMemoryAdapter, digest_of, facts_of, stored
from tests.simulated_aws import notification, sqs_record

LAMBDAS = "handlers.lambdas"
BUCKET = "inbox-bucket"
QUEUES = {
    "EVENTS_QUEUE_URL": "events",
    "EVENTS_DEAD_LETTERS_URL": "events-dead-letters",
    "PARTS_QUEUE_URL": "parts",
    "PARTS_DEAD_LETTERS_URL": "parts-dead-letters",
}

# The variables that each function reads.
NEEDED = {
    "split_files": ["INBOX_BUCKET", "EVENTS_QUEUE_URL", "EVENTS_DEAD_LETTERS_URL"],
    "record_events": [
        "TABLE_NAME",
        "EVENTS_QUEUE_URL",
        "PARTS_QUEUE_URL",
        "EVENTS_DEAD_LETTERS_URL",
    ],
    "post_parts": ["TABLE_NAME", "PARTS_DEAD_LETTERS_URL", "WAITING_DAYS"],
}


class Deployment:
    """A bucket and queues in moto, and the functions as a new process imports them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.s3: S3Client = clients.build_s3_client()
        self.sqs: SQSClient = clients.build_sqs_client()
        self.s3.create_bucket(Bucket=BUCKET)
        self.urls = {
            name: self.sqs.create_queue(QueueName=name)["QueueUrl"] for name in QUEUES.values()
        }
        monkeypatch.setenv("INBOX_BUCKET", BUCKET)
        monkeypatch.setenv("WAITING_DAYS", "7")
        for variable, name in QUEUES.items():
            monkeypatch.setenv(variable, self.urls[name])

        # How often the functions made each client.
        self.built: Counter[str] = Counter()
        for name in ("build_s3_client", "build_sqs_client", "build_dynamodb_client"):
            monkeypatch.setattr(clients, name, self._counted(name, getattr(clients, name)))

        # All of them, as the wiring keeps what it has built. `handlers` also holds `lambdas` as
        # an attribute, which has to go too.
        for module in [name for name in sys.modules if f"{name}.".startswith(f"{LAMBDAS}.")]:
            monkeypatch.delitem(sys.modules, module)
        monkeypatch.delattr(handlers, "lambdas", raising=False)
        self.handlers: dict[str, Callable[[Any, object], Any]] = {
            name: getattr(importlib.import_module(f"{LAMBDAS}.{name}.{name}"), name)
            for name in NEEDED
        }

    def _counted(self, name: str, build: Callable[[], Any]) -> Callable[[], Any]:
        def counted() -> Any:
            self.built[name] += 1
            return build()

        return counted

    def call(self, function: str, *messages: Any) -> None:
        """Pass one batch to a function, which has to acknowledge all of it."""
        response = self.handlers[function]({"Records": list(messages)}, None)
        assert response == {"batchItemFailures": []}

    def upload(self, name: str, events: list[Event]) -> None:
        body = "\n".join(map(event_to_json, events)).encode()
        self.s3.put_object(Bucket=BUCKET, Key=name, Body=body)
        self.call("split_files", sqs_record("m0", notification(name)))

    def receive(self, queue: str) -> list[Any]:
        """Up to ten messages, taken off the queue, as Lambda passes them on."""
        url = self.urls[queue]
        response = self.sqs.receive_message(
            QueueUrl=url, MaxNumberOfMessages=10, MessageAttributeNames=["All"]
        )
        records = []
        for message in response.get("Messages", []):
            attributes = {
                name: value["StringValue"]
                for name, value in message.get("MessageAttributes", {}).items()
            }
            records.append(sqs_record(message["MessageId"], message["Body"], attributes))
            self.sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
        return records

    def drain(self, queue: str, function: str) -> None:
        while messages := self.receive(queue):
            self.call(function, *messages)


@pytest.fixture
def deployment(aws: None, monkeypatch: pytest.MonkeyPatch) -> Deployment:
    monkeypatch.setenv("TABLE_NAME", "no-table")
    return Deployment(monkeypatch)


@pytest.mark.db
def test_a_window_goes_through_the_three_functions(
    client: DynamoDBClient, table_name: str, aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TABLE_NAME", table_name)
    monkeypatch.setattr(clients, "build_dynamodb_client", lambda: client)
    deployment = Deployment(monkeypatch)
    data = generate(1, 20)
    notice = Notice("N-12", date(2027, 1, 1), "New fee", "The fee for EUR is 3.1% + 0.30.")

    # The close event in a second file, so that it does not have to wait for 30 real seconds.
    deployment.upload("inbox/the facts.jsonl", [notice, *facts_of(data)])
    deployment.drain("events", "record_events")
    deployment.upload("inbox/the close.jsonl", [data.close])
    deployment.drain("events", "record_events")
    deployment.drain("parts", "post_parts")

    expected = LedgerInMemoryAdapter()
    assert build_window_closing_service(stored(facts_of(data)), expected, workers=1).close_window(
        data.close
    )
    assert digest_of(LedgerDynamoDbAdapter(client, table_name)) == digest_of(expected)
    assert len(FactDynamoDbAdapter(client, table_name).list_posted_parts("w1")) == 1
    # Recorded, and not counted as a fact of the window.
    assert NoticeDynamoDbAdapter(client, table_name).find_notice("N-12") == notice
    assert deployment.receive("events-dead-letters") == []
    assert deployment.receive("parts-dead-letters") == []


@pytest.mark.db
def test_a_day_goes_to_the_calendar_and_to_every_section(
    client: DynamoDBClient, table_name: str, aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TABLE_NAME", table_name)
    monkeypatch.setattr(clients, "build_dynamodb_client", lambda: client)
    deployment = Deployment(monkeypatch)
    day = event_to_json(DayStartedEvent(date(2027, 1, 8))).replace(
        "2027-01-08", "2027-01-08T06:00:00Z"
    )

    deployment.call("record_events", sqs_record("m0", day))

    assert CalendarDynamoDbAdapter(client, table_name).find_latest_day() == date(2027, 1, 8)
    sections = []
    while messages := deployment.receive("parts"):
        sections += [json.loads(message["body"]) for message in messages]
    assert sorted(section["index"] for section in sections) == list(range(16))
    assert {(section["type"], section["day"]) for section in sections} == {
        ("waiting_section", "2027-01-08")
    }

    # A window that is posted after it finds the day in the table.
    sale = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    deployment.call("record_events", sqs_record("m1", event_to_json(sale)))
    close = WindowClosedEvent("close", "w1", 1, 0, date(2027, 1, 1))
    deployment.call("record_events", sqs_record("m2", event_to_json(close)))
    deployment.drain("parts", "post_parts")

    ledger = LedgerDynamoDbAdapter(client, table_name)
    assert ledger.list_open_exceptions() == [build_missing_in_settlement_exception(sale)]
    assert ledger.list_waiting_payments() == set()
    assert deployment.receive("events-dead-letters") == []
    assert deployment.receive("parts-dead-letters") == []


@pytest.mark.db
def test_the_setting_of_the_waiting_days_reaches_late_windows_and_sections(
    client: DynamoDBClient, table_name: str, aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TABLE_NAME", table_name)
    monkeypatch.setattr(clients, "build_dynamodb_client", lambda: client)
    deployment = Deployment(monkeypatch)
    monkeypatch.setenv("WAITING_DAYS", "3")
    # Both windows are 3 days old on 8 January, which is not overdue with the usual 7.
    first = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
    late = PaymentCapturedEvent("c2", "w2", make_ref(2), 1000, "USD", 30)

    def post_window(sale: PaymentCapturedEvent) -> None:
        close = WindowClosedEvent("close", sale.window_id, 1, 0, date(2027, 1, 5))
        for event in (sale, close):
            deployment.call("record_events", sqs_record("m0", event_to_json(event)))
        deployment.drain("parts", "post_parts")

    post_window(first)
    day = event_to_json(DayStartedEvent(date(2027, 1, 8)))
    deployment.call("record_events", sqs_record("m1", day))
    deployment.drain("parts", "post_parts")
    ledger = LedgerDynamoDbAdapter(client, table_name)
    assert ledger.list_open_exceptions() == [build_missing_in_settlement_exception(first)]

    post_window(late)

    expected = [
        build_missing_in_settlement_exception(first),
        build_missing_in_settlement_exception(late),
    ]
    assert Counter(ledger.list_open_exceptions()) == Counter(expected)
    assert deployment.receive("parts-dead-letters") == []


# int() would read "1_0" as 10, and take the signs, spaces and digits of other scripts as well.
@pytest.mark.parametrize("value", ["0", "366", "7.5", "seven", "1_0", "+7", "-7", " 7", "\u0667"])
def test_waiting_days_that_are_no_number_from_1_to_365_are_refused_by_name(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("WAITING_DAYS", value)
    with pytest.raises(RuntimeError, match="WAITING_DAYS"):
        deployment.call("post_parts")


def test_what_can_never_work_goes_to_the_dead_letters_of_its_queue(deployment: Deployment) -> None:
    deployment.s3.put_object(Bucket=BUCKET, Key="inbox/a.jsonl", Body=b"{\x00}")
    deployment.call("split_files", sqs_record("m0", notification("inbox/a.jsonl")))
    deployment.call("record_events", sqs_record("m1", "not an event"))
    [line, event] = deployment.receive("events-dead-letters")
    assert line["messageAttributes"]["file"]["stringValue"] == "inbox/a.jsonl"
    assert event["body"] == "not an event"

    deployment.call("post_parts", sqs_record("m2", "not a part"))
    [part] = deployment.receive("parts-dead-letters")
    assert part["body"] == "not a part"


def test_the_tests_here_know_every_function() -> None:
    modules = pkgutil.iter_modules(importlib.import_module(LAMBDAS).__path__)
    assert {module.name for module in modules if module.ispkg} == set(NEEDED)


@pytest.mark.parametrize("function", NEEDED)
def test_a_second_call_builds_no_new_client(deployment: Deployment, function: str) -> None:
    assert deployment.built.total() == 0
    deployment.call(function)
    built = deployment.built.copy()
    assert set(built.values()) == {1}

    deployment.call(function)

    assert deployment.built == built


@pytest.mark.parametrize(
    ("function", "variable"),
    [(function, variable) for function, variables in NEEDED.items() for variable in variables],
)
def test_a_missing_environment_variable_is_named(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, function: str, variable: str
) -> None:
    value = os.environ[variable]
    monkeypatch.delenv(variable)
    with pytest.raises(RuntimeError, match=variable):
        deployment.call(function)

    # The next call looks again.
    monkeypatch.setenv(variable, value)
    deployment.call(function)
