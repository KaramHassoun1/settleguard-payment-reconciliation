"""The check for a deployed stack, against an imitation of one. Nothing here calls AWS."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from itertools import count, pairwise
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.stub import ANY, Stubber
from mypy_boto3_dynamodb import DynamoDBClient
from mypy_boto3_s3 import S3Client
from mypy_boto3_sqs import SQSClient

from domain.models.events import (
    DayStartedEvent,
    Event,
    Evidence,
    Notice,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.journal_entry import JournalEntry
from domain.models.message_codec import event_from_json
from domain.models.payment_match import ExceptionReason, ReconciliationException
from domain.models.payment_ref import is_valid_ref, make_ref
from external.aws import client as clients
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.s3.adapters.file_s3_adapter import FileS3Adapter
from handlers.aws_check import checks, measure, watching
from handlers.aws_check import command as command_line
from handlers.aws_check import stack as deployed_stack
from synthetic.generator import Dataset, generate
from tests.assembly import AnyFactStore, AnyLedger
from tests.fakes import FactInMemoryAdapter, LedgerInMemoryAdapter, digest_of
from tests.simulated_aws import Pipeline

# For every test here, so that a mistake cannot reach a real stack.
pytestmark = pytest.mark.usefixtures("no_credentials")

START = datetime(2026, 12, 28, 12, 0, 30, tzinfo=UTC)
INBOX = "inbox-bucket"
DEAD_LETTERS = {
    "FilesDeadLettersUrl": "files-dead-letters",
    "EventsDeadLettersUrl": "events-dead-letters",
    "PartsDeadLettersUrl": "parts-dead-letters",
}
# What CloudWatch calls the metrics, by the IDs that the check gives them.
METRICS = {
    "conflicts": "TransactionConflict",
    "throttled": "WriteThrottleEvents",
    "write_units": "ConsumedWriteCapacityUnits",
}
MEASURED = {"conflicts": [3.0, 4.0], "throttled": [2.0], "write_units": [300.0, 41.0]}
# The stacks in the order in which they are read, with the outputs that the check needs of them.
STACKS = {
    "settleguard-dev-alerts": [],
    "settleguard-dev-storage": ["TableName"],
    "settleguard-dev-post-parts": ["PartsDeadLettersUrl"],
    "settleguard-dev-record-events": ["EventsDeadLettersUrl"],
    "settleguard-dev-split-files": ["InboxName", "FilesDeadLettersUrl"],
}

type WindowEvent = PaymentCapturedEvent | SettlementRow | WindowClosedEvent


def window_event(line: str) -> WindowEvent:
    event = event_from_json(line)
    assert not isinstance(event, DayStartedEvent | Notice)  # which the check never uploads
    return event


NO_STACK = ("ValidationError", "Stack with id settleguard-dev-alerts does not exist")
URL = "https://service.us-east-1.amazonaws.com"
OUT_OF_REACH = EndpointConnectionError(endpoint_url=URL)


def refusal(code: str, status: int = 400) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": "No."},
            "ResponseMetadata": {
                "HTTPStatusCode": status,
                "RequestId": "r1",
                "HostId": "h1",
                "HTTPHeaders": {},
                "RetryAttempts": 4,
            },
        },
        "Read",
    )


def is_late(name: str) -> bool:
    return name.endswith("-late.jsonl")


class Announced:
    """A port that calls `before` with the name of everything that is read from it."""

    def __init__(self, port: object, before: Callable[[str], None]) -> None:
        self._port = port
        self._before = before

    def __getattr__(self, name: str) -> Any:
        self._before(name)
        return getattr(self._port, name)


class ImitatedStack:
    """A deployed stack as the check sees it, with a clock that moves only while the check sleeps.

    S3 and SQS are in moto. The functions are the simulated Pipeline, which gets what was uploaded
    whenever the check sleeps. CloudFormation and CloudWatch are stubs, which also refuse a request
    or a response that does not fit the description of the service.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        report: Path,
        facts: AnyFactStore,
        ledger: AnyLedger,
        table: str = "table",
    ) -> None:
        self.table = table
        self.seconds = 0.0
        # A check that is still not done by then is taken for one that does not end.
        self.longest_seconds = 1000
        self.pipeline = Pipeline(facts, ledger, seed=1)
        # Whether the functions do their work, and what happens to a file on its way to them.
        self.works = True
        self.damage: Callable[[bytes], bytes] = lambda content: content
        # Everything uploaded, by the name of the file.
        self.files: dict[str, list[WindowEvent]] = {}
        # Called with the name of each read and upload of the check. It can raise in place of an
        # answer. An upload has its content by then, so the lines it was made from are used up.
        self.before_read: Callable[[str], None] = lambda name: None

        self._s3: S3Client = clients.build_s3_client()
        region = self._s3.meta.region_name
        # S3 has to be told the Region, except for us-east-1, which it refuses to hear.
        where: Any = {"CreateBucketConfiguration": {"LocationConstraint": region}}
        self._s3.create_bucket(Bucket=INBOX, **({} if region == "us-east-1" else where))
        self.sqs: SQSClient = clients.build_sqs_client()
        self.urls = {
            output: self.sqs.create_queue(QueueName=name)["QueueUrl"]
            for output, name in DEAD_LETTERS.items()
        }
        cloudformation, cloudwatch = (
            clients.build_cloudformation_client(),
            clients.build_cloudwatch_client(),
        )
        self._cloudformation, self._cloudwatch = Stubber(cloudformation), Stubber(cloudwatch)
        self._cloudformation.activate()
        self._cloudwatch.activate()
        monkeypatch.setattr(clients, "build_cloudformation_client", lambda: cloudformation)
        monkeypatch.setattr(clients, "build_cloudwatch_client", lambda: cloudwatch)
        upload = clients.build_upload_client()
        monkeypatch.setattr(clients, "build_upload_client", lambda: upload)
        monkeypatch.setattr(clients, "build_sqs_client", lambda: self.sqs)
        for client, operation in (
            (upload, "s3.PutObject"),
            (self.sqs, "sqs.GetQueueAttributes"),
            (cloudwatch, "cloudwatch.GetMetricData"),
        ):
            # Before the client sends anything, so that it does not try again in real time, and
            # before a stub looks for its answer.
            client.meta.events.register(
                f"provide-client-params.{operation}",
                lambda model, **_: self.before_read(model.name),
            )
        # How long each read of a dead-letter queue asked to wait for a message.
        self.waits: list[int] = []
        self.sqs.meta.events.register("provide-client-params.sqs.ReceiveMessage", self._not_waiting)
        for name, port in (("FactDynamoDbAdapter", facts), ("LedgerDynamoDbAdapter", ledger)):
            announced = Announced(port, lambda read: self.before_read(read))
            monkeypatch.setattr(deployed_stack, name, lambda client, table, port=announced: port)
        self._report = report

    def _not_waiting(self, params: dict[str, Any], **_: object) -> None:
        """moto would wait in real time for a message that it does not have."""
        self.waits.append(params.get("WaitTimeSeconds", 0))
        params["WaitTimeSeconds"] = 0

    def check(
        self,
        *options: str,
        rows: int | None = 40,
        measured: Mapping[str, list[float]] | ClientError | None = MEASURED,
        codes: Mapping[str, tuple[str, str]] | None = None,
        refused: str = "",
    ) -> int:
        """Run the check and return its status.

        `measured` is what CloudWatch answers in the end, or None if it is not asked. `codes` has
        the status of a metric on both pages, if it is not that of a complete answer. `refused` is
        the error it gives when it is asked before the upload.
        """
        outputs = {"InboxName": INBOX, "TableName": self.table, **self.urls}
        for name, needed in STACKS.items():
            described = stack_description({output: outputs[output] for output in needed}, name=name)
            self._cloudformation.add_response("describe_stacks", described, {"StackName": name})
        # Asked once before the upload. CloudWatch refuses a time that ends when it starts.
        minute = {
            "MetricDataQueries": ANY,
            "StartTime": self.now() - timedelta(minutes=1),
            "EndTime": self.now(),
        }
        if refused:
            self._cloudwatch.add_client_error(
                "get_metric_data", refused, "No.", expected_params=minute
            )
        else:
            self._cloudwatch.add_response("get_metric_data", {"MetricDataResults": []}, minute)
        if isinstance(measured, ClientError):
            problem = measured.response["Error"]
            self._cloudwatch.add_client_error("get_metric_data", problem["Code"], "No.")
        elif measured is not None:
            self._expect_metrics(measured, codes or {})
        self._report.unlink(missing_ok=True)
        size = [] if rows is None else ["--rows", str(rows)]

        status = command_line.main(
            ["run", *size, "--json", str(self._report), *options],
            now=self.now,
            sleep=self.sleep,
        )

        self._cloudformation.assert_no_pending_responses()
        self._cloudwatch.assert_no_pending_responses()
        return status

    @property
    def report(self) -> Any:
        """What the last run wrote as JSON."""
        return json.loads(self._report.read_text())

    def now(self) -> datetime:
        return START + timedelta(seconds=self.seconds)

    def sleep(self, seconds: float) -> None:
        self.seconds += seconds
        if self.seconds > self.longest_seconds:
            raise RuntimeError("the check does not end")
        for object in self._s3.list_objects_v2(Bucket=INBOX).get("Contents", []):
            name = object["Key"]
            if name not in self.files:
                content = self._s3.get_object(Bucket=INBOX, Key=name)["Body"].read()
                self.files[name] = [window_event(line) for line in content.decode().splitlines()]
                self.pipeline.upload(name, self.damage(content))
        if self.works:
            self.pipeline.clock.now = int(self.seconds)
            self.pipeline.run(until=int(self.seconds))
        for output, queue in (
            ("FilesDeadLettersUrl", self.pipeline.files_dead_letters),
            ("EventsDeadLettersUrl", self.pipeline.events_dead_letters),
            ("PartsDeadLettersUrl", self.pipeline.parts_dead_letters),
        ):
            for message in queue.receive(len(queue)):
                self.set_aside(message.body, output, message.attributes)

    def set_aside(
        self,
        body: str,
        output: str = "EventsDeadLettersUrl",
        attributes: Mapping[str, str] | None = None,
    ) -> None:
        """Put a message in a dead-letter queue."""
        self.sqs.send_message(
            QueueUrl=self.urls[output],
            MessageBody=body,
            MessageAttributes={
                name: {"DataType": "String", "StringValue": value}
                for name, value in (attributes or {}).items()
            },
        )

    def window_files(self) -> list[list[WindowEvent]]:
        """The files of the generated windows, without those of late payouts."""
        return [events for name, events in self.files.items() if not is_late(name)]

    def uploaded(self) -> list[WindowEvent]:
        return [event for events in self.window_files() for event in events]

    def late(self) -> list[WindowEvent]:
        """What was uploaded as late payouts."""
        return [event for name, events in self.files.items() if is_late(name) for event in events]

    def _expect_metrics(
        self, measured: Mapping[str, list[float]], codes: Mapping[str, tuple[str, str]]
    ) -> None:
        """Answer with the first value of each metric on one page, and the others on the next."""
        request = {
            "MetricDataQueries": [
                {
                    "Id": id,
                    "MetricStat": {
                        "Metric": {
                            "Namespace": "AWS/DynamoDB",
                            "MetricName": name,
                            "Dimensions": [{"Name": "TableName", "Value": self.table}],
                        },
                        "Period": 60,
                        "Stat": "Sum",
                    },
                }
                for id, name in METRICS.items()
            ],
            "StartTime": self.now(),
            "EndTime": ANY,
        }
        first, others = [], []
        for id, values in measured.items():
            codes_of_pages = codes.get(id, ("PartialData", "Complete"))
            first.append({"Id": id, "Values": values[:1], "StatusCode": codes_of_pages[0]})
            others.append({"Id": id, "Values": values[1:], "StatusCode": codes_of_pages[1]})
        self._cloudwatch.add_response(
            "get_metric_data", {"MetricDataResults": first, "NextToken": "more"}, request
        )
        self._cloudwatch.add_response(
            "get_metric_data", {"MetricDataResults": others}, {**request, "NextToken": "more"}
        )


def stack_description(
    outputs: Mapping[str, str],
    status: str = "CREATE_COMPLETE",
    name: str = "settleguard-dev-storage",
) -> Any:
    return {
        "Stacks": [
            {
                "StackName": name,
                "CreationTime": START,
                "StackStatus": status,
                "Outputs": [
                    {"OutputKey": name, "OutputValue": value} for name, value in outputs.items()
                ],
            }
        ]
    }


type MakeStack = Callable[[AnyLedger], ImitatedStack]


@pytest.fixture
def make_stack(aws: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MakeStack:
    """Makes a stack that keeps its table in memory."""

    def make(ledger: AnyLedger) -> ImitatedStack:
        return ImitatedStack(monkeypatch, tmp_path / "report.json", FactInMemoryAdapter(), ledger)

    return make


@pytest.fixture
def stack(make_stack: MakeStack) -> ImitatedStack:
    return make_stack(LedgerInMemoryAdapter())


@pytest.mark.db
def test_a_correct_pipeline_passes(
    client: DynamoDBClient,
    table_name: str,
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    stack = ImitatedStack(monkeypatch, tmp_path / "report.json", facts, ledger, table_name)

    assert stack.check() == 0

    report = stack.report
    assert report["passed"] is True
    assert (report["parts"], report["posted_parts"]) == (1, 1)
    assert report["dead_letters"] == {}
    # The table holds nothing else, so the digest of all of it is that of the window.
    assert report["ledger"]["digest"] == report["ledger"]["expected_digest"] == digest_of(ledger)
    assert report["ledger"]["entries"] == len(ledger.list_entries()) > 40
    assert report["ledger"]["exceptions"] == len(ledger.list_open_exceptions()) > 0
    # The table holds nothing else, so every line of its list is of this window.
    assert report["ledger"]["waiting"] == report["ledger"]["expected_waiting"]
    assert report["ledger"]["waiting"] == len(ledger.list_waiting_payments())
    assert report["late"]["window_id"] == f"{report['window_id']}-late"
    assert report["late"]["posted"] is True
    assert report["late"]["rows"] > 0
    # Taken off the list, which the rows of the first window never do.
    assert len(unpaid(stack.uploaded())) == report["late"]["rows"] + len(
        ledger.list_waiting_payments()
    )
    statuses = ledger.list_payment_statuses()
    paid = [event.payment_ref for event in stack.late() if isinstance(event, SettlementRow)]
    assert {statuses[ref] for ref in paid} == {"SETTLED"}
    printed = capsys.readouterr().out
    assert report["window_id"] in printed
    assert printed.splitlines()[-1] == "Result: passed"


def test_the_events_go_up_shuffled_and_repeated_in_new_files(stack: ImitatedStack) -> None:
    assert stack.check() == 0

    assert len(stack.window_files()) == 4
    assert all(name.startswith("inbox/") and name.endswith(".jsonl") for name in stack.files)
    events = stack.uploaded()
    different = set(events)
    assert len(events) == stack.report["uploaded_events"] == len(different) * 105 // 100
    assert {event.window_id for event in events} == {stack.report["window_id"]}
    # Captures and rows are mixed in every file, not one kind after the other.
    for file in stack.window_files():
        kinds = [type(event) for event in file]
        assert sum(one is not other for one, other in pairwise(kinds)) > 5


def test_the_files_go_up_with_time_for_a_slow_line(
    stack: ImitatedStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = []

    def files(client: Any, bucket: str) -> FileS3Adapter:
        limits.append((client.meta.config.connect_timeout, client.meta.config.read_timeout))
        return FileS3Adapter(client, bucket)

    monkeypatch.setattr(deployed_stack, "FileS3Adapter", files)

    assert stack.check() == 0

    assert limits == [(60, 60)]


def test_by_default_the_window_has_1000_rows(stack: ImitatedStack) -> None:
    assert stack.check(rows=None) == 0

    assert (stack.report["rows"], stack.report["seed"]) == (1000, 1)
    assert sum(isinstance(event, SettlementRow) for event in set(stack.uploaded())) == 1000


def test_two_runs_on_one_stack_both_pass(stack: ImitatedStack) -> None:
    assert stack.check() == 0
    first = stack.report
    assert stack.check() == 0

    assert len(stack.window_files()) == 8
    assert stack.report["window_id"] != first["window_id"]
    # The ledger holds both windows now, and each run counts its own.
    assert stack.report["ledger"]["entries"] == first["ledger"]["entries"]
    refs = [
        {event.payment_ref for event in file if isinstance(event, PaymentCapturedEvent)}
        for file in stack.window_files()
    ]
    assert set.union(*refs[:4]).isdisjoint(set.union(*refs[4:]))


def test_windows_made_at_almost_the_same_time_share_nothing() -> None:
    first, second = (
        measure.new_window(40, 1, START + timedelta(milliseconds=number)) for number in range(2)
    )

    assert first.data.close.window_id != second.data.close.window_id
    refs = [{capture.payment_ref for capture in window.data.captures} for window in (first, second)]
    assert refs[0].isdisjoint(refs[1])


def test_the_window_of_a_run_that_timed_out_can_be_made_again(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    said_before_the_upload: list[str] = []

    def before_read(name: str) -> None:
        if name == "PutObject":
            said_before_the_upload.append(capsys.readouterr().err)

    stack.before_read = before_read
    stack.works = False

    assert stack.check("--seed", "5", "--timeout-minutes", "2", measured=None) == 1

    report = stack.report
    # The ID of the window carries its date.
    again = generate(5, 40, report["window_id"], report["first_ref"], START.date())
    assert set(again.events()) == set(stack.uploaded())
    inputs = f"40 rows, seed 5, first reference {report['first_ref']}"
    assert said_before_the_upload[0] == f"uploading window {report['window_id']}: {inputs}\n"
    assert f"Window {report['window_id']}: {inputs}. " in capsys.readouterr().out


def test_the_time_runs_from_the_start_of_the_run_to_the_last_part(stack: ImitatedStack) -> None:
    stack.works = False
    waited: list[float] = []

    def sleep(seconds: float) -> None:
        waited.append(seconds)
        stack.works = sum(waited) >= 100
        ImitatedStack.sleep(stack, seconds)

    stack.sleep = sleep  # type: ignore[method-assign]

    assert stack.check() == 0

    # The close event may have had to wait for facts that came after it, for 30 seconds.
    assert 100 <= stack.report["seconds"] <= 140
    assert stack.report["seconds_at_least"] == stack.report["seconds"] - 2
    # The metrics arrive late, so the check gives them three more minutes.
    assert stack.seconds == stack.report["seconds"] + stack.report["late"]["seconds"] + 180


def test_the_last_part_can_be_posted_while_the_check_still_looks(stack: ImitatedStack) -> None:
    def before_read(name: str) -> None:
        # A look asks for the parts and for three queues, so it takes 4 seconds.
        if name in ("list_posted_parts", "GetQueueAttributes"):
            stack.seconds += 1

    looks: list[float] = []

    def sleep(seconds: float) -> None:
        # Only the sleeps between looks at the first window.
        ImitatedStack.sleep(stack, seconds)
        # The stack sees a new file when somebody sleeps, so this also leaves out the first sleep
        # after the late upload.
        if not any(map(is_late, stack.files)):
            looks.append(stack.seconds)

    stack.before_read = before_read
    stack.sleep = sleep  # type: ignore[method-assign]

    assert stack.check() == 0

    # When the last look without the part began, and the one with it. The last sleep is another.
    *_, without, with_it = looks
    assert stack.report["seconds_at_least"] == without
    assert stack.report["seconds"] == with_it + 4


def test_by_default_the_wait_ends_after_three_hours(
    stack: ImitatedStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watching, "POLL_SECONDS", 600)
    stack.longest_seconds = 24 * 60 * 60
    stack.works = False

    assert stack.check(measured=None) == 1

    assert stack.report["seconds"] == 3 * 60 * 60


def unknown_payment(uploaded: Sequence[Event]) -> str:
    """The reference of a payment that is in a row but not in our books."""
    captured = {event.payment_ref for event in uploaded if isinstance(event, PaymentCapturedEvent)}
    claimed = {event.payment_ref for event in uploaded if isinstance(event, SettlementRow)}
    return min(filter(is_valid_ref, claimed - captured))


def last_settlement(entries: Sequence[JournalEntry]) -> JournalEntry:
    return [entry for entry in entries if entry.kind == "settlement"][-1]


def without_an_entry(entries: list[JournalEntry], uploaded: Sequence[Event]) -> list[JournalEntry]:
    return entries[1:]


def with_a_second_settlement(
    entries: list[JournalEntry], uploaded: Sequence[Event]
) -> list[JournalEntry]:
    settlement = last_settlement(entries)
    return [*entries, replace(settlement, entry_id=f"{settlement.entry_id}:again")]


def with_an_unknown_payment(
    entries: list[JournalEntry], uploaded: Sequence[Event]
) -> list[JournalEntry]:
    ref = unknown_payment(uploaded)
    return [*entries, replace(entries[0], entry_id=f"capture:{ref}", payment_ref=ref)]


def with_a_foreign_reference(
    entries: list[JournalEntry], uploaded: Sequence[Event]
) -> list[JournalEntry]:
    # It cites an event of this window, which is all that ties it to the window.
    return [*entries, replace(entries[0], entry_id="capture:other", payment_ref=make_ref(0))]


def with_another_amount(
    entries: list[JournalEntry], uploaded: Sequence[Event]
) -> list[JournalEntry]:
    first, *others = entries
    lines = tuple(replace(line, amount_minor=line.amount_minor + 1) for line in first.lines)
    return [replace(first, lines=lines), *others]


def with_a_payment_not_settled(
    statuses: dict[str, str], uploaded: Sequence[Event]
) -> dict[str, str]:
    settled = next(ref for ref, status in statuses.items() if status == "SETTLED")
    return {**statuses, settled: "CAPTURED"}


def with_the_status_of_an_unknown_payment(
    statuses: dict[str, str], uploaded: Sequence[Event]
) -> dict[str, str]:
    return {**statuses, unknown_payment(uploaded): "CAPTURED"}


def without_an_exception(
    exceptions: list[ReconciliationException], uploaded: Sequence[Event]
) -> list[ReconciliationException]:
    return exceptions[1:]


def with_another_exception(
    exceptions: list[ReconciliationException], uploaded: Sequence[Event]
) -> list[ReconciliationException]:
    window_id = exceptions[0].window_id
    return [
        *exceptions,
        ReconciliationException(
            window_id, ExceptionReason.FEE_MISMATCH, (Evidence(window_id, "other"),)
        ),
    ]


@pytest.mark.parametrize(
    ("read", "change"),
    [
        ("list_entries", without_an_entry),
        ("list_entries", with_a_second_settlement),
        ("list_entries", with_an_unknown_payment),
        ("list_entries", with_a_foreign_reference),
        ("list_entries", with_another_amount),
        ("list_payment_statuses", with_a_payment_not_settled),
        ("list_payment_statuses", with_the_status_of_an_unknown_payment),
        ("list_open_exceptions", without_an_exception),
        ("list_open_exceptions", with_another_exception),
    ],
)
def test_a_wrong_ledger_fails_the_check(
    make_stack: MakeStack,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    read: str,
    change: Callable[[Any, Sequence[Event]], Any],
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    correct = getattr(ledger, read)
    monkeypatch.setattr(ledger, read, lambda: change(correct(), stack.uploaded()))

    assert stack.check() == 1

    assert stack.report["passed"] is False
    assert stack.report["ledger"]["digest"] != stack.report["ledger"]["expected_digest"]
    printed = capsys.readouterr().out
    assert "\nledger          FAILED" in printed
    assert printed.splitlines()[-1] == "Result: FAILED"


def unpaid(uploaded: Sequence[Event]) -> set[str]:
    """The references of the captured payments that no row names, which wait for a payout."""
    claimed = {event.payment_ref for event in uploaded if isinstance(event, SettlementRow)}
    captured = {event.payment_ref for event in uploaded if isinstance(event, PaymentCapturedEvent)}
    return captured - claimed


def test_the_report_counts_the_payments_that_wait(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    assert stack.check(rows=None) == 0

    expected = len(unpaid(stack.uploaded()))
    ledger = stack.report["ledger"]
    expected -= stack.report["late"]["rows"]
    assert expected > 0
    assert (ledger["expected_waiting"], ledger["waiting"]) == (expected, expected)
    line = f"waiting list    ok ({expected} payments of {expected} expected)"
    assert line in capsys.readouterr().out.splitlines()


type Lines = set[tuple[date, str]]


def without_a_line(lines: Lines, uploaded: Sequence[Event]) -> Lines:
    # The last one, which gets no late payout.
    gone = max(unpaid(uploaded))
    return {(day, ref) for day, ref in lines if ref != gone}


def with_a_settled_payment(lines: Lines, uploaded: Sequence[Event]) -> Lines:
    claimed = {event.payment_ref for event in uploaded if isinstance(event, SettlementRow)}
    paid = min(claimed - unpaid(uploaded) - {unknown_payment(uploaded)})
    return lines | {(START.date(), paid)}


def with_one_line_for_another(lines: Lines, uploaded: Sequence[Event]) -> Lines:
    # As many lines as expected, so that only the references tell.
    return with_a_settled_payment(without_a_line(lines, uploaded), uploaded)


@pytest.mark.parametrize(
    "change", [without_a_line, with_a_settled_payment, with_one_line_for_another]
)
def test_a_wrong_waiting_list_fails_the_check(
    make_stack: MakeStack,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[Lines, Sequence[Event]], Lines],
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    correct = ledger.list_waiting_payments
    monkeypatch.setattr(
        ledger, "list_waiting_payments", lambda: change(correct(), stack.uploaded())
    )

    assert stack.check(rows=None) == 1

    assert stack.report["passed"] is False
    # Nothing else is wrong.
    assert stack.report["ledger"]["digest"] == stack.report["ledger"]["expected_digest"]
    assert "\nwaiting list    FAILED (" in capsys.readouterr().out


def test_payments_of_others_on_the_waiting_list_do_not_count(
    make_stack: MakeStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    correct = ledger.list_waiting_payments
    monkeypatch.setattr(
        ledger, "list_waiting_payments", lambda: correct() | {(START.date(), make_ref(0))}
    )

    assert stack.check() == 0

    assert stack.report["ledger"]["waiting"] == stack.report["ledger"]["expected_waiting"]


def test_the_window_has_the_date_of_the_run_in_utc() -> None:
    # Early on the next day where the clock is two hours ahead of UTC.
    ahead = datetime(2026, 12, 29, 1, 0, tzinfo=timezone(timedelta(hours=2)))

    window = measure.new_window(40, 1, ahead)

    assert window.data.close.window_date == date(2026, 12, 28)


def test_the_late_payouts_pay_the_first_ten_waiting_payments_in_a_file_of_their_own(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    assert stack.check(rows=None) == 0

    [name] = [name for name in stack.files if is_late(name)]
    window_id = stack.report["window_id"]
    assert name == f"inbox/{window_id}-late.jsonl"
    assert {event.window_id for event in stack.late()} == {f"{window_id}-late"}
    *rows, close = stack.late()
    first_ten = sorted(unpaid(stack.uploaded()))[:10]
    assert len(unpaid(stack.uploaded())) > len(first_ten) == 10
    captures = {e.payment_ref: e for e in stack.uploaded() if isinstance(e, PaymentCapturedEvent)}
    paid = {}
    for row in rows:
        assert isinstance(row, SettlementRow)
        paid[row.payment_ref] = (row.gross_minor, row.fee_minor, row.currency)
    assert paid == {
        ref: (captures[ref].amount_minor, captures[ref].expected_fee_minor, captures[ref].currency)
        for ref in first_ten
    }
    assert isinstance(close, WindowClosedEvent)
    assert close == WindowClosedEvent(close.event_id, close.window_id, 0, 10, START.date())
    late = stack.report["late"]
    assert (late["rows"], late["posted"]) == (10, True)
    line = f"late payouts    ok (10 rows in window {window_id}-late, posted after 2 s)"
    assert line in capsys.readouterr().out.splitlines()


def refusing_deletes(params: Mapping[str, Any], **_: object) -> None:
    """What AWS answers if the right to take a line off the waiting list does not work."""
    if any("Delete" in action for action in params["TransactItems"]):
        raise refusal("AccessDeniedException")


@pytest.mark.db
def test_a_refused_delete_fails_the_check_after_ten_minutes(
    client: DynamoDBClient,
    table_name: str,
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    facts, ledger = (
        FactDynamoDbAdapter(client, table_name),
        LedgerDynamoDbAdapter(client, table_name),
    )
    stack = ImitatedStack(monkeypatch, tmp_path / "report.json", facts, ledger, table_name)
    # As SQS does, for 6 times the time limit of the function.
    stack.pipeline.parts.hides_failed_for = 30 * 60
    event = "provide-client-params.dynamodb.TransactWriteItems"
    client.meta.events.register(event, refusing_deletes)
    try:
        status = stack.check()
    finally:
        client.meta.events.unregister(event, refusing_deletes)

    assert status == 1
    report = stack.report
    assert report["passed"] is False
    assert report["dead_letters"] == {}
    assert (report["late"]["posted"], report["late"]["seconds"]) == (False, 600)
    # Far from the three hours of the run.
    assert stack.seconds < 900
    assert report["ledger"]["waiting"] > report["ledger"]["expected_waiting"]
    printed = capsys.readouterr().out
    assert "\nlate payouts    FAILED (" in printed
    assert "not posted after 600 s)" in printed
    assert "The log of the function post-parts tells why" in printed
    assert "dynamodb:DeleteItem" in printed
    assert "--timeout-minutes" not in printed
    assert printed.splitlines()[-1] == "Result: FAILED"


def test_a_late_payment_that_still_waits_fails_the_check(
    make_stack: MakeStack, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    correct = ledger.list_waiting_payments

    def waiting() -> Lines:
        late = [event for event in stack.late() if isinstance(event, SettlementRow)]
        return correct() | {(START.date(), late[0].payment_ref)}

    monkeypatch.setattr(ledger, "list_waiting_payments", waiting)

    assert stack.check() == 1

    assert stack.report["late"]["posted"] is True
    assert "\nwaiting list    FAILED (" in capsys.readouterr().out


def test_late_payouts_that_are_not_posted_fail_the_check_although_the_ledger_is_right(
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    facts = FactInMemoryAdapter()
    correct = facts.list_posted_parts
    # Its entries are written, but not the record that its part is done.
    monkeypatch.setattr(
        facts, "list_posted_parts", lambda id: set() if id.endswith("-late") else correct(id)
    )
    stack = ImitatedStack(monkeypatch, tmp_path / "report.json", facts, LedgerInMemoryAdapter())

    assert stack.check() == 1

    report = stack.report
    assert report["ledger"]["digest"] == report["ledger"]["expected_digest"]
    assert report["dead_letters"] == {}
    assert (report["passed"], report["late"]["posted"]) == (False, False)
    assert capsys.readouterr().out.splitlines()[-1] == "Result: FAILED"


def late_file_goes_wrong(stack: ImitatedStack) -> None:
    """The first line of the late payouts loses its end on the way."""
    stack.damage = lambda content: (
        content.replace(b"}", b"", 1) if b'-late"' in content else content
    )


def test_a_dead_letter_during_the_second_wait_fails_the_check(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    late_file_goes_wrong(stack)

    assert stack.check() == 1

    report = stack.report
    assert report["dead_letters"] == {"events-dead-letters": 1}
    assert report["late"]["posted"] is False
    # The dead letter ends the wait.
    assert report["late"]["seconds"] < 60
    printed = capsys.readouterr().out
    assert "\nlate payouts    FAILED (" in printed
    [reason] = report["dead_letter_reasons"]["events-dead-letters"]
    assert f"\nreason          events-dead-letters: {reason}\n" in printed
    assert report["late"]["dead_lettered"] is True
    why = "See the dead letters above and the logs of the functions."
    assert f"A dead letter ended the wait. {why}" in printed
    assert "dynamodb:DeleteItem" not in printed


def test_a_dead_letter_that_shows_after_the_wait_for_late_payouts_did_not_end_it(
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    facts = FactInMemoryAdapter()
    correct = facts.list_posted_parts
    monkeypatch.setattr(
        facts, "list_posted_parts", lambda id: set() if id.endswith("-late") else correct(id)
    )
    stack = ImitatedStack(monkeypatch, tmp_path / "report.json", facts, LedgerInMemoryAdapter())

    def sleep(seconds: float) -> None:
        ImitatedStack.sleep(stack, seconds)
        if seconds == measure.METRICS_DELAY_SECONDS:
            stack.set_aside("late")

    stack.sleep = sleep  # type: ignore[method-assign]

    assert stack.check() == 1

    report = stack.report
    assert report["dead_letters"] == {"events-dead-letters": 1}
    assert (report["late"]["posted"], report["late"]["dead_lettered"]) == (False, False)
    printed = capsys.readouterr().out
    assert "A dead letter ended the wait" not in printed
    assert "The log of the function post-parts tells why" in printed


def test_the_report_shows_why_the_dead_letters_are_there(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    why = "PostingConflictError: PAY-1 cannot be changed,\nalthough its card has not moved"
    stack.set_aside("a part", "PartsDeadLettersUrl", {"reason": why})
    # Moved there by SQS, which gives no reason.
    stack.set_aside("another", "PartsDeadLettersUrl")

    assert stack.check(measured=None) == 1

    assert stack.report["dead_letter_reasons"] == {"parts-dead-letters": [why]}
    line = "reason          parts-dead-letters: " + " ".join(why.split())
    assert line in capsys.readouterr().out.splitlines()
    # Reading them does not hide them from whoever looks next.
    url = stack.urls["PartsDeadLettersUrl"]
    seen = stack.sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10)["Messages"]
    assert len(seen) == 2


def test_dead_letters_that_cannot_be_read_are_still_counted(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.set_aside("from an earlier run")
    stack.sqs.meta.events.register(
        "provide-client-params.sqs.ReceiveMessage", lambda **_: stack.before_read("Receive")
    )
    out_of_order(stack, refusal("AccessDenied", 403), 0, 9999, "Receive")

    assert stack.check(measured=None) == 1

    assert stack.report["dead_letters"] == {"events-dead-letters": 1}
    assert stack.report["dead_letter_reasons"] == {}
    printed = capsys.readouterr()
    assert "AccessDenied" in printed.err
    assert "\nreason          events-dead-letters: could not be read\n" in printed.out


def test_a_window_without_a_waiting_payment_passes_and_says_so(
    stack: ImitatedStack, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def nothing_waits(*arguments: Any) -> Dataset:
        data = generate(*arguments)
        captures = tuple(c for c in data.captures if c not in data.waiting)
        close = replace(data.close, expected_captures=len(captures))
        return replace(data, captures=captures, close=close, waiting=frozenset())

    monkeypatch.setattr(measure, "generate", nothing_waits)

    assert stack.check() == 0

    assert stack.report["late"] is None
    assert len(stack.files) == 4
    printed = capsys.readouterr().out
    assert "\nlate payouts    not tried, because no payment of the window waits\n" in printed


def test_the_wait_for_late_payouts_ends_with_the_timeout_of_the_run(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    def before_read(name: str) -> None:
        if name == "PutObject" and stack.seconds > 0:
            stack.works = False

    stack.before_read = before_read

    assert stack.check("--timeout-minutes", "2") == 1

    assert stack.report["late"]["posted"] is False
    # Both waits together, then the metrics.
    assert 300 <= stack.seconds < 310
    assert (stack.report["late"]["sent"], stack.report["late"]["cut_short"]) == (True, True)
    printed = capsys.readouterr().out
    assert "The timeout of the run left less than 10 minutes" in printed
    assert "--timeout-minutes" in printed
    assert "post-parts" in printed


def first_window_posted_at(stack: ImitatedStack, seconds: float) -> None:
    """The look that sees the first window as posted takes until then. Late payouts stay."""

    def before_read(name: str) -> None:
        if name == "list_posted_parts" and stack.seconds >= 32 and stack.works:
            stack.seconds = seconds
            stack.works = False

    stack.before_read = before_read


def test_late_payouts_with_no_time_left_are_not_uploaded_and_fail_the_check(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    first_window_posted_at(stack, 125)

    assert stack.check("--timeout-minutes", "2") == 1

    report = stack.report
    assert report["posted_parts"] == 1
    late = report["late"]
    assert (late["sent"], late["posted"], late["cut_short"]) == (False, False, True)
    assert not any(map(is_late, stack.files))
    # The ledger is compared with what was sent.
    assert report["ledger"]["digest"] == report["ledger"]["expected_digest"]
    assert report["ledger"]["waiting_ok"] is True
    printed = capsys.readouterr().out
    assert "not sent)" in printed
    assert "No time was left for late payouts" in printed
    assert "dynamodb:DeleteItem" not in printed
    assert printed.splitlines()[-1] == "Result: FAILED"


def test_late_payouts_with_a_few_seconds_left_say_that_the_run_ran_out_of_time(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    first_window_posted_at(stack, 115)

    assert stack.check("--timeout-minutes", "2") == 1

    late = stack.report["late"]
    assert (late["sent"], late["posted"], late["cut_short"]) == (True, False, True)
    assert any(map(is_late, stack.files))
    printed = capsys.readouterr().out
    assert "The timeout of the run left less than 10 minutes" in printed
    assert "dynamodb:DeleteItem" not in printed


def test_a_dropout_during_the_wait_for_late_payouts_does_not_end_the_run(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    def before_read(name: str) -> None:
        if name == "list_posted_parts" and stack.seconds > 32 and stack.seconds < 60:
            raise OUT_OF_REACH

    stack.before_read = before_read

    assert stack.check() == 0

    assert stack.report["late"]["posted"] is True
    assert "trying again" in capsys.readouterr().err


def test_late_payouts_out_of_sight_until_their_time_is_up_end_the_run(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    out_of_order(stack, OUT_OF_REACH, 33, 9999, "list_posted_parts")

    assert stack.check(measured=None) == 2

    assert 630 <= stack.seconds < 650
    last = capsys.readouterr().err.splitlines()[-1]
    [window_id] = {event.window_id for event in stack.late()}
    assert f"how window {window_id} ended" in last


def test_a_trial_balance_that_is_not_zero_fails_the_check(
    stack: ImitatedStack, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An entry cannot be made out of balance, so the answer is replaced.
    monkeypatch.setattr(checks, "balances_to_zero", lambda entries: False)

    assert stack.check() == 1

    assert stack.report["ledger"]["digest"] == stack.report["ledger"]["expected_digest"]
    assert "trial balance   FAILED" in capsys.readouterr().out.splitlines()


def test_a_dead_letter_stops_the_wait(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    # The first line of every file loses its end, so facts are missing and the window stays open.
    stack.damage = lambda content: content.replace(b"}", b"", 1)

    assert stack.check(measured=None) == 1

    assert stack.seconds < 60
    report = stack.report
    assert report["dead_letters"] == {"events-dead-letters": 4}
    assert (report["passed"], report["posted_parts"]) == (False, 0)
    assert (report["ledger"], report["writes"], report["late"]) == (None, None, None)
    printed = capsys.readouterr().out
    assert "\ndead letters    FAILED (4 in events-dead-letters)" in printed
    assert "\nlate payouts    not tried, because the window was given up\n" in printed


def test_a_dead_letter_that_shows_late_fails_the_check(stack: ImitatedStack) -> None:
    def sleep(seconds: float) -> None:
        ImitatedStack.sleep(stack, seconds)
        if seconds > 100:
            stack.set_aside("late")

    stack.sleep = sleep  # type: ignore[method-assign]

    assert stack.check() == 1

    assert stack.report["posted_parts"] == 1
    assert stack.report["dead_letters"] == {"events-dead-letters": 1}


def test_a_dead_letter_beside_a_posted_window_is_why_late_payouts_are_not_tried(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    def before_read(name: str) -> None:
        # In the look that sees the window as posted.
        if name == "list_posted_parts" and stack.seconds >= 32:
            stack.set_aside("beside")

    stack.before_read = before_read

    assert stack.check(measured=None) == 1

    report = stack.report
    assert (report["posted_parts"], report["late"]) == (1, None)
    line = "\nlate payouts    not tried, because a dead letter showed\n"
    assert line in capsys.readouterr().out


@pytest.mark.parametrize(("output", "queue"), DEAD_LETTERS.items())
def test_nothing_is_uploaded_beside_an_old_dead_letter(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str], output: str, queue: str
) -> None:
    stack.set_aside("from an earlier run", output)
    # Somebody is looking at it, which hides it from others for a while.
    assert stack.sqs.receive_message(QueueUrl=stack.urls[output])["Messages"]
    stack.waits.clear()

    assert stack.check(measured=None) == 1

    assert stack.seconds == 0
    assert stack.report["dead_letters"] == {queue: 1}
    assert stack.report["uploaded_events"] == 0
    stack.sleep(1)
    assert stack.files == {}
    printed = capsys.readouterr().out
    assert "Nothing was uploaded" in printed
    # Short polling can miss a message of a real queue, so each read waits for a moment.
    assert stack.waits == [1]
    assert f"\nreason          {queue}: could not be read\n" in printed


def out_of_order(
    stack: ImitatedStack, error: BaseException, start: float, end: float, read: str = ""
) -> None:
    """Answer the check with an error for a time, whatever it reads or only for one read."""

    def before_read(name: str) -> None:
        if start <= stack.seconds < end and read in ("", name):
            raise error

    stack.before_read = before_read


@pytest.mark.parametrize("read", ["GetQueueAttributes", "list_posted_parts"])
@pytest.mark.parametrize(
    "error",
    [
        OUT_OF_REACH,
        ConnectTimeoutError(endpoint_url=URL),
        ReadTimeoutError(endpoint_url=URL),
        ConnectionClosedError(endpoint_url=URL),
        refusal("InternalError", 503),
        refusal("ThrottlingException"),
    ],
    ids=lambda error: type(error).__name__ if isinstance(error, Exception) else error,
)
def test_a_dropout_during_the_wait_does_not_end_the_run(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str], error: Exception, read: str
) -> None:
    # The window is posted after 32 seconds.
    out_of_order(stack, error, 20, 60, read)

    assert stack.check() == 0

    # The time of the last part is known only to lie within the dropout.
    assert (stack.report["seconds_at_least"], stack.report["seconds"]) == (18, 60)
    printed = capsys.readouterr()
    assert "\nparts posted    ok (1 of 1 after 18 to 60 s)" in printed.out
    # Said once, and not every two seconds.
    [line] = [line for line in printed.err.splitlines() if "trying again" in line]
    assert str(error) in line


@pytest.mark.parametrize(
    "read",
    [
        "GetQueueAttributes",
        "list_entries",
        "list_payment_statuses",
        "list_open_exceptions",
        "list_waiting_payments",
        "GetMetricData",
    ],
)
def test_a_dropout_after_the_wait_does_not_end_the_run(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str], read: str
) -> None:
    # Both windows are posted by then, and the wait for the metrics is still on.
    out_of_order(stack, OUT_OF_REACH, 230, 260, read)

    assert stack.check() == 0

    assert stack.seconds == 260
    assert stack.report["writes"]["units"] == 341
    assert "trying again" in capsys.readouterr().err


def uploads_fail(stack: ImitatedStack, error: Exception, attempts: Collection[int]) -> None:
    """Fail these attempts to upload a file, numbered from 1 over all files."""
    numbers = count(1)

    def before_read(name: str) -> None:
        if name == "PutObject" and next(numbers) in attempts:
            raise error

    stack.before_read = before_read


@pytest.mark.parametrize(
    "error",
    [
        OUT_OF_REACH,
        ConnectionClosedError(endpoint_url=URL),
        ReadTimeoutError(endpoint_url=URL),
        # What S3 answers when the content comes too slowly. It has the status of a refusal.
        refusal("RequestTimeout"),
        refusal("SlowDown", 503),
    ],
    ids=["out of reach", "closed", "no answer", "too slow", "busy"],
)
def test_a_dropout_during_the_upload_sends_the_whole_file_again(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    # The first two attempts for the second file, and the first one for the last.
    uploads_fail(stack, error, {2, 3, 6})

    assert stack.check() == 0

    names = sorted(name for name in stack.files if not is_late(name))
    assert [name[-8:] for name in names] == [f"-{n}.jsonl" for n in range(1, 5)]
    assert [len(events) for events in stack.window_files()] == [21] * 4
    assert stack.report["uploaded_events"] == 84
    lines = capsys.readouterr().err.splitlines()
    assert len([line for line in lines if "trying again" in line and str(error) in line]) == 2


def test_a_timeout_during_the_upload_says_that_some_files_went_up(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    uploads_fail(stack, OUT_OF_REACH, range(3, 9999))

    assert stack.check("--timeout-minutes", "2", measured=None) == 2

    assert 120 <= stack.seconds < 130
    printed = capsys.readouterr()
    assert printed.out == ""
    last = printed.err.splitlines()[-1]
    assert len(stack.files) == 2
    [window_id] = {event.window_id for event in stack.uploaded()}
    assert window_id in last
    assert "at least 2 of 4 files" in last
    assert str(OUT_OF_REACH) in last


def test_a_refusal_during_the_upload_ends_the_run_at_once(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    uploads_fail(stack, refusal("AccessDenied", 403), {2})

    assert stack.check(measured=None) == 2

    assert stack.seconds == 0
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "AccessDenied" in printed.err.splitlines()[-1]
    stack.sleep(1)
    assert len(stack.files) == 1


def test_a_run_that_cannot_see_the_window_until_the_timeout_names_it(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    out_of_order(stack, OUT_OF_REACH, 20, 9999)

    # Not 1, because the window may well be posted.
    assert stack.check("--timeout-minutes", "2", measured=None) == 2

    assert 120 <= stack.seconds < 130
    printed = capsys.readouterr()
    assert printed.out == ""
    [window_id] = {event.window_id for event in stack.uploaded()}
    assert window_id in printed.err.splitlines()[-1]
    assert str(OUT_OF_REACH) in printed.err.splitlines()[-1]


def test_a_run_that_cannot_read_the_ledger_until_the_timeout_names_the_window(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    out_of_order(stack, OUT_OF_REACH, 200, 9999, "list_entries")

    assert stack.check("--timeout-minutes", "2", measured=None) == 2

    # The three minutes for the metrics are not taken from the two.
    assert 300 <= stack.seconds < 310
    printed = capsys.readouterr()
    assert printed.out == ""
    [window_id] = {event.window_id for event in stack.uploaded()}
    assert window_id in printed.err.splitlines()[-1]


def test_metrics_out_of_reach_until_the_timeout_leave_the_result_of_the_ledger(
    stack: ImitatedStack,
) -> None:
    out_of_order(stack, OUT_OF_REACH, 200, 9999, "GetMetricData")

    assert stack.check("--timeout-minutes", "2", measured=None) == 0

    assert 300 <= stack.seconds < 310
    assert stack.report["passed"] is True
    problem = stack.report["writes"]["problem"]
    assert str(OUT_OF_REACH) in problem
    # How the window ended is known.
    assert "so the writes of this run are not known:" in problem
    assert stack.report["window_id"] not in problem


@pytest.mark.parametrize(
    ("wrong", "verdict"),
    [
        ("nothing", "ledger ok, trial balance ok, waiting list ok, dead letters ok"),
        ("ledger", "ledger FAILED, trial balance ok, waiting list ok, dead letters ok"),
        ("trial balance", "ledger ok, trial balance FAILED, waiting list ok, dead letters ok"),
        ("dead letters", "ledger ok, trial balance ok, waiting list ok, dead letters FAILED"),
        ("waiting list", "ledger ok, trial balance ok, waiting list FAILED, dead letters ok"),
    ],
)
def test_the_verdict_is_said_before_the_metrics_are_asked_for(
    make_stack: MakeStack,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wrong: str,
    verdict: str,
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    if wrong == "ledger":
        monkeypatch.setattr(ledger, "list_open_exceptions", list)
    elif wrong == "trial balance":
        monkeypatch.setattr(checks, "balances_to_zero", lambda entries: False)
    elif wrong == "waiting list":
        correct = ledger.list_waiting_payments
        monkeypatch.setattr(
            ledger,
            "list_waiting_payments",
            lambda: with_a_settled_payment(correct(), stack.uploaded()),
        )

    def sleep(seconds: float) -> None:
        ImitatedStack.sleep(stack, seconds)
        if seconds > 100 and wrong == "dead letters":
            stack.set_aside("late")

    stack.sleep = sleep  # type: ignore[method-assign]
    # Somebody has no patience for the metrics.
    out_of_order(stack, KeyboardInterrupt(), 200, 9999, "GetMetricData")
    with pytest.raises(KeyboardInterrupt):
        stack.check(measured=None)

    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines()[-1] == verdict


@pytest.mark.parametrize(
    ("code", "temporary"),
    [
        ("ProvisionedThroughputExceededException", True),
        ("RequestLimitExceeded", True),
        ("RequestThrottled", True),
        ("RequestTimeout", True),
        ("RequestTimeoutException", True),
        ("ThrottledException", True),
        ("Throttling", True),
        ("ThrottlingException", True),
        ("TooManyRequestsException", True),
        ("AccessDenied", False),
        ("ExpiredToken", False),
        ("ValidationError", False),
    ],
)
def test_only_an_answer_that_passes_with_time_is_temporary(code: str, temporary: bool) -> None:
    assert deployed_stack.is_temporary(refusal(code)) is temporary


@pytest.mark.parametrize("code", ["ExpiredTokenException", "AccessDeniedException"])
@pytest.mark.parametrize(("read", "start"), [("list_posted_parts", 10), ("list_entries", 230)])
def test_a_refusal_ends_the_run_at_once(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str], code: str, read: str, start: int
) -> None:
    out_of_order(stack, refusal(code), start, 9999, read)

    assert stack.check(measured=None) == 2

    assert start <= stack.seconds < start + 15
    printed = capsys.readouterr()
    assert printed.out == ""
    assert code in printed.err.splitlines()[-1]


def test_the_wait_ends_at_the_timeout(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.works = False

    assert stack.check("--timeout-minutes", "2", measured=None) == 1

    assert 120 <= stack.report["seconds"] == stack.seconds < 130
    assert (stack.report["parts"], stack.report["posted_parts"]) == (1, 0)
    assert "\nparts posted    FAILED (0 of 1 after 120 s)" in capsys.readouterr().out


def test_the_cost_comes_from_the_consumed_units(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    units = [1_000_000.0, 599_999.5, 0.5]
    assert stack.check(measured={**MEASURED, "write_units": units}) == 0

    writes, ledger = stack.report["writes"], stack.report["ledger"]
    assert (writes["conflicts"], writes["throttled"]) == (7, 2)
    assert (writes["units"], writes["cost_microdollars"]) == (1_600_000, 1_000_000)
    events = [*stack.uploaded(), *stack.late()]
    facts = {event for event in events if not event.event_id.endswith("-close")}
    # Each waiting payment was put on the list, and each late row takes one off.
    lines = len(unpaid(stack.uploaded())) + stack.report["late"]["rows"]
    assert lines > 0
    estimate = 4 * len(facts) + 4 * ledger["expected_entries"] + 2 * lines
    assert writes["estimated_units"] == estimate
    assert writes["estimated_cost_microdollars"] == estimate * 625 // 1000
    printed = capsys.readouterr().out.splitlines()
    assert "conflicts       7" in printed
    assert "throttled       2" in printed
    assert (
        "write units     1,600,000, or $1.00 for writes alone at the price of us-east-1" in printed
    )
    dollars = writes["estimated_cost_microdollars"] / 1_000_000
    [line] = [line for line in printed if line.startswith("Estimate, not measured: ")]
    assert f"{estimate:,} write units, or ${dollars:.4f}" in line


@pytest.mark.parametrize(
    ("region", "price_region", "microdollars", "dollars"),
    [
        ("us-east-1", "us-east-1", 1_000_000, "$1.00"),
        ("eu-north-1", "eu-north-1", 1_072_000, "$1.07"),
        # A Region whose price the check does not know.
        ("eu-west-1", "us-east-1", 1_000_000, "$1.00"),
    ],
)
def test_the_cost_names_the_region_whose_price_it_uses(
    make_stack: MakeStack,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    region: str,
    price_region: str,
    microdollars: int,
    dollars: str,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", region)
    stack = make_stack(LedgerInMemoryAdapter())

    assert stack.check(measured={**MEASURED, "write_units": [1_600_000.0]}) == 0

    writes = stack.report["writes"]
    assert (writes["price_region"], writes["cost_microdollars"]) == (price_region, microdollars)
    # The estimate is next to it, so it has to use the same price.
    assert (
        writes["estimated_cost_microdollars"]
        == writes["estimated_units"] * microdollars // 1_600_000
    )
    cost = f"{dollars} for writes alone at the price of {price_region}"
    assert f"\nwrite units     1,600,000, or {cost}\n" in capsys.readouterr().out


def test_a_cost_that_is_not_known_yet_is_not_shown_as_zero(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    assert stack.check(measured={"conflicts": [], "throttled": [], "write_units": []}) == 0

    # Without writes, nothing has arrived yet, so a count of 0 conflicts means nothing either.
    writes = stack.report["writes"]
    names = ("conflicts", "throttled", "units", "cost_microdollars")
    assert [writes[name] for name in names] == [None] * 4
    assert writes["estimated_units"] > 0
    printed = capsys.readouterr().out
    for line in ("conflicts    ", "throttled    ", "write units  "):
        assert f"\n{line}   not reported\n" in printed
    assert f"\nreason          {writes['problem']}\n" in printed


@pytest.mark.parametrize(
    "codes",
    [("InternalError", "Complete"), ("Complete", "Forbidden"), ("PartialData", "PartialData")],
)
def test_a_metric_without_a_complete_answer_is_not_reported(
    stack: ImitatedStack, codes: tuple[str, str]
) -> None:
    assert stack.check(codes={"conflicts": codes}) == 0
    writes = stack.report["writes"]
    assert (writes["conflicts"], writes["throttled"], writes["units"]) == (None, 2, 341)
    assert "TransactionConflict" in writes["problem"]

    assert stack.check(codes={"write_units": codes}) == 0
    writes = stack.report["writes"]
    assert (writes["conflicts"], writes["throttled"], writes["units"]) == (None, None, None)
    assert "ConsumedWriteCapacityUnits" in writes["problem"]


def test_a_refusal_of_the_metrics_ends_the_run_before_the_upload(
    stack: ImitatedStack, capsys: pytest.CaptureFixture[str]
) -> None:
    assert stack.check(measured=None, refused="AccessDenied") == 2

    assert "AccessDenied" in one_line(capsys)
    stack.sleep(1)
    assert stack.files == {}


@pytest.mark.parametrize("status", [0, 1])
def test_a_refusal_of_the_metrics_at_the_end_leaves_the_result_of_the_ledger(
    make_stack: MakeStack,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    ledger = LedgerInMemoryAdapter()
    stack = make_stack(ledger)
    if status == 1:
        monkeypatch.setattr(ledger, "list_open_exceptions", list)

    assert stack.check(measured=refusal("AccessDenied")) == status

    report = stack.report
    assert report["passed"] is (status == 0)
    assert report["ledger"]["entries"] == report["ledger"]["expected_entries"] > 40
    assert report["writes"]["units"] is None
    assert "AccessDenied" in report["writes"]["problem"]
    printed = capsys.readouterr().out
    assert f"\nledger          {'FAILED' if status else 'ok'} (" in printed
    assert f"\nreason          {report['writes']['problem']}\n" in printed


ARN = "arn:aws:sqs:us-east-1:123456789012:settleguard-dev-events-queue"
LOGS = "/aws/lambda/settleguard-dev-split-files"


class Account:
    """What the services answer when they are asked for leftovers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stubs = {}
        for name in ("build_cloudformation_client", "build_tagging_client", "build_logs_client"):
            client = getattr(clients, name)()
            self._stubs[name] = Stubber(client)
            self._stubs[name].activate()
            monkeypatch.setattr(clients, name, lambda client=client: client)

    def leftovers(
        self,
        stacks: Mapping[str, str] | None = None,
        tagged: Sequence[str] = (),
        logs: Sequence[str] = (),
        environment: str | None = None,
    ) -> int:
        """Run the command on an account that holds these things, and return its status.

        `stacks` has the status of each stack that is there.
        """
        names = [name.replace("-dev-", f"-{environment or 'dev'}-") for name in STACKS]
        cloudformation = self._stubs["build_cloudformation_client"]
        for name in names:
            asked = {"StackName": name}
            if stacks and name in stacks:
                described = stack_description({}, stacks[name], name)
                cloudformation.add_response("describe_stacks", described, asked)
            else:
                cloudformation.add_client_error("describe_stacks", *NO_STACK, expected_params=asked)
        # Every answer comes in two pages, with the first thing alone on the first.
        request: dict[str, Any] = {
            "TagFilters": [
                {"Key": "project", "Values": ["settleguard"]},
                {"Key": "environment", "Values": [environment or "dev"]},
            ]
        }
        resources = [{"ResourceARN": arn} for arn in tagged]
        self._stubs["build_tagging_client"].add_response(
            "get_resources",
            {"ResourceTagMappingList": resources[:1], "PaginationToken": "more"},
            request,
        )
        self._stubs["build_tagging_client"].add_response(
            "get_resources",
            {"ResourceTagMappingList": resources[1:]},
            {**request, "PaginationToken": "more"},
        )
        request = {"logGroupNamePrefix": f"/aws/lambda/settleguard-{environment or 'dev'}-"}
        groups = [{"logGroupName": group} for group in logs]
        self._stubs["build_logs_client"].add_response(
            "describe_log_groups", {"logGroups": groups[:1], "nextToken": "more"}, request
        )
        self._stubs["build_logs_client"].add_response(
            "describe_log_groups", {"logGroups": groups[1:]}, {**request, "nextToken": "more"}
        )

        result = command_line.main(["leftovers", *(["--env", environment] if environment else [])])

        for stub in self._stubs.values():
            stub.assert_no_pending_responses()
        return result


@pytest.fixture
def account(aws: None, monkeypatch: pytest.MonkeyPatch) -> Account:
    return Account(monkeypatch)


def test_leftovers_are_listed(account: Account, capsys: pytest.CaptureFixture[str]) -> None:
    left = {
        "settleguard-dev-storage": "CREATE_COMPLETE",
        "settleguard-dev-split-files": "DELETE_FAILED",
    }

    status = account.leftovers(left, [ARN], [LOGS])

    assert status == 1
    printed = capsys.readouterr().out
    assert printed.splitlines()[:4] == [
        "stack           settleguard-dev-storage (CREATE_COMPLETE)",
        "stack           settleguard-dev-split-files (DELETE_FAILED)",
        f"tagged          {ARN}",
        f"log group       {LOGS}",
    ]
    assert "linger" in printed

    assert account.leftovers() == 0
    printed = capsys.readouterr().out
    assert printed == "Nothing is left of the environment dev in us-east-1.\n"


def test_every_page_of_the_leftovers_is_listed(
    account: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [str(number) for number in range(3)]

    assert account.leftovers(tagged=names, logs=names) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [f"tagged          {name}" for name in names]
    assert lines[3:6] == [f"log group       {name}" for name in names]


@pytest.mark.parametrize(
    "found",
    [
        *({"stacks": {name: "CREATE_COMPLETE"}} for name in STACKS),
        {"tagged": [ARN]},
        {"logs": [LOGS]},
    ],
    ids=lambda found: next(iter(found)),
)
def test_any_single_leftover_is_enough(
    account: Account, found: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert account.leftovers(**found) == 1

    # Only tags outlive what they were on.
    assert ("linger" in capsys.readouterr().out) == ("tagged" in found)


def test_leftovers_of_another_environment(
    account: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    logs = "/aws/lambda/settleguard-qa-split-files"

    assert account.leftovers(environment="qa", logs=[logs]) == 1

    assert capsys.readouterr().out == f"log group       {logs}\n"


@pytest.mark.parametrize("command", ["run", "leftovers"])
def test_without_credentials_it_says_so(no_credentials: None, command: str) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "handlers.aws_check", command],
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == "aws_check: Unable to locate credentials\n"


@pytest.mark.parametrize("command", ["run", "leftovers"])
def test_the_sign_in_of_aws_login_is_understood(
    no_credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    config = tmp_path / "config"
    config.write_text("[default]\nlogin_session = arn:aws:sts::123456789012:assumed-role/Me/me\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    # No sign-in is kept there. Without the library that reads one, it is not even looked for.
    monkeypatch.setenv("AWS_LOGIN_CACHE_DIRECTORY", str(tmp_path))

    assert command_line.main([command]) == 2

    line = one_line(capsys)
    assert "aws login" in line
    assert "Missing Dependency" not in line


def one_line(capsys: pytest.CaptureFixture[str]) -> str:
    """The only line that was printed, which has to be on stderr."""
    printed = capsys.readouterr()
    assert printed.out == ""
    [line] = printed.err.splitlines()
    return line


@pytest.mark.parametrize("command", ["run", "leftovers"])
@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [("AWS_DEFAULT_REGION", None, "region"), ("AWS_PROFILE", "missing", "profile (missing)")],
)
def test_without_a_region_or_the_profile_it_says_so(
    no_credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    variable: str,
    value: str | None,
    message: str,
) -> None:
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)

    assert command_line.main([command]) == 2

    assert message in one_line(capsys)


@pytest.mark.parametrize(
    ("command", "code", "message", "shown"),
    [
        ("run", *NO_STACK, "there is no stack settleguard-dev-alerts in us-east-1"),
        ("run", "ExpiredToken", "The security token is expired", "The security token is expired"),
        ("leftovers", "ExpiredToken", "The security token is expired", "is expired"),
        ("run", "AccessDenied", "User is not authorized", "User is not authorized"),
        ("leftovers", "AccessDenied", "User is not authorized", "User is not authorized"),
        ("leftovers", "ValidationError", "1 error:\nbad stackName", "1 error: bad stackName"),
    ],
)
def test_what_cloudformation_refuses_is_one_line(
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    code: str,
    message: str,
    shown: str,
) -> None:
    cloudformation = clients.build_cloudformation_client()
    monkeypatch.setattr(clients, "build_cloudformation_client", lambda: cloudformation)
    with Stubber(cloudformation) as stub:
        stub.add_client_error("describe_stacks", code, message)

        assert command_line.main([command]) == 2

    assert shown in one_line(capsys)


def test_a_stack_that_is_not_finished_is_named_with_its_status(
    aws: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cloudformation = clients.build_cloudformation_client()
    monkeypatch.setattr(clients, "build_cloudformation_client", lambda: cloudformation)
    with Stubber(cloudformation) as stub:
        alerts, storage, *_ = STACKS
        stub.add_response("describe_stacks", stack_description({}, name=alerts))
        stub.add_response("describe_stacks", stack_description({}, "CREATE_IN_PROGRESS", storage))

        assert command_line.main(["run"]) == 2

    line = one_line(capsys)
    assert "settleguard-dev-storage" in line
    assert "CREATE_IN_PROGRESS" in line
    assert "TableName" in line


def test_a_refusal_during_the_run_is_reported_without_a_traceback(
    stack: ImitatedStack, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sqs = clients.build_sqs_client()
    monkeypatch.setattr(clients, "build_sqs_client", lambda: sqs)
    with Stubber(sqs) as stub:
        stub.add_client_error("get_queue_attributes", "AccessDenied", "User is not authorized")

        assert stack.check(measured=None) == 2

    assert "User is not authorized" in one_line(capsys)


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["run", "--rows", "19"],
        ["run", "--rows", "many"],
        ["run", "--timeout-minutes", "0"],
        ["leftovers", "--rows", "40"],
    ],
)
def test_options_that_make_no_sense_are_refused(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as refusal:
        command_line.main(arguments)

    assert refusal.value.code == 2


def test_a_report_that_cannot_be_written_stops_the_run_before_the_upload(
    stack: ImitatedStack, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing" / "report.json"

    with pytest.raises(SystemExit) as refused:
        command_line.main(["run", "--json", str(path)], now=stack.now, sleep=stack.sleep)

    assert refused.value.code == 2
    assert str(path) in capsys.readouterr().err
    stack.sleep(1)
    assert stack.files == {}


def test_a_run_that_does_not_happen_leaves_the_report_as_it_was(tmp_path: Path) -> None:
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    old.write_text("{}")

    # There are no credentials.
    assert command_line.main(["run", "--json", str(old)]) == 2
    assert command_line.main(["run", "--json", str(new)]) == 2

    assert old.read_text() == "{}"
    assert not new.exists()
