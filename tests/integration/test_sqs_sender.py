from collections.abc import Iterator
from typing import Any

import pytest
from mypy_boto3_sqs import SQSClient

from domain.models.message import OutgoingMessage
from external.aws.client import (
    build_cloudformation_client,
    build_cloudwatch_client,
    build_dynamodb_client,
    build_logs_client,
    build_s3_client,
    build_sqs_client,
    build_tagging_client,
    build_upload_client,
)
from external.dynamodb.client.local import build_local_dynamodb_client
from external.sqs.adapters.message_sqs_adapter import MessageSendError, MessageSqsAdapter
from tests.conftest import temporary_table

pytestmark = pytest.mark.usefixtures("aws")


class Queue:
    """A queue in moto that records every batch sent to it and can fail chosen messages."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.client: SQSClient = build_sqs_client()
        self.url = self.client.create_queue(QueueName="events")["QueueUrl"]
        # The bodies of each request, and the delays slept between them.
        self.requests: list[list[str]] = []
        self.delays: list[float] = []
        # How many more times to fail the message with this body.
        self.failures: dict[str, int] = {}
        # The delay that each message asked SQS for, by its body.
        self.delay_seconds: dict[str, int] = {}
        self._send = self.client.send_message_batch
        monkeypatch.setattr(self.client, "send_message_batch", self._send_some)

    def _send_some(self, *, QueueUrl: str, Entries: list[Any]) -> Any:
        self.requests.append([entry["MessageBody"] for entry in Entries])
        self.delay_seconds |= {entry["MessageBody"]: entry["DelaySeconds"] for entry in Entries}
        passed, failed = [], []
        for entry in Entries:
            if self.failures.get(entry["MessageBody"], 0):
                self.failures[entry["MessageBody"]] -= 1
                failed.append({"Id": entry["Id"], "Code": "InternalError", "SenderFault": False})
            else:
                passed.append(entry)
        response: Any = self._send(QueueUrl=QueueUrl, Entries=passed) if passed else {}
        return {**response, "Failed": failed} if failed else response

    def sender(self, workers: int = 1) -> MessageSqsAdapter:
        return MessageSqsAdapter(self.client, self.url, workers=workers, sleep=self.delays.append)

    def received(self) -> Iterator[Any]:
        while True:
            response = self.client.receive_message(
                QueueUrl=self.url,
                MaxNumberOfMessages=10,
                MessageAttributeNames=["All"],
                VisibilityTimeout=600,
            )
            if not response.get("Messages"):
                return
            yield from response["Messages"]

    def bodies(self) -> list[str]:
        return sorted(message["Body"] for message in self.received())


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Queue:
    return Queue(monkeypatch)


def numbered(count: int) -> list[str]:
    return [f"{number:02}" for number in range(count)]


@pytest.mark.parametrize("workers", [1, 8])
def test_a_batch_holds_ten_messages_at_most(queue: Queue, workers: int) -> None:
    queue.sender(workers).send_messages(OutgoingMessage(body) for body in numbered(25))

    assert sorted(len(request) for request in queue.requests) == [5, 10, 10]
    assert queue.bodies() == numbered(25)


def test_nothing_to_send_makes_no_request(queue: Queue) -> None:
    queue.sender().send_messages([])
    queue.sender(workers=8).send_messages(iter(()))

    assert queue.requests == []


def test_a_batch_stays_within_one_mebibyte(queue: Queue) -> None:
    bodies = [letter * 600_000 for letter in "abc"]

    queue.sender().send_messages([OutgoingMessage(body) for body in bodies])

    assert [len(request) for request in queue.requests] == [1, 1, 1]
    assert queue.bodies() == bodies


@pytest.mark.parametrize(("extra", "requests"), [(0, 1), (1, 2)])
def test_attributes_count_towards_the_size_of_a_batch(
    queue: Queue, extra: int, requests: int
) -> None:
    # Name, type and value: 4 + 6 + 100 bytes for each message, in a batch of 1,048,576.
    attributes = {"name": "v" * 100}
    half = 1_048_576 // 2 - 110
    messages = [
        OutgoingMessage("a" * half, attributes=attributes),
        OutgoingMessage("b" * (half + extra), attributes=attributes),
    ]

    queue.sender().send_messages(messages)

    assert len(queue.requests) == requests


def test_the_size_is_counted_in_bytes(queue: Queue) -> None:
    queue.sender().send_messages([OutgoingMessage("é" * 300_000), OutgoingMessage("è" * 300_000)])

    assert len(queue.requests) == 2


def test_messages_that_failed_are_sent_again_and_only_those(queue: Queue) -> None:
    queue.failures = {"01": 1, "03": 2}

    queue.sender().send_messages([OutgoingMessage(body) for body in numbered(5)])

    assert queue.requests == [numbered(5), ["01", "03"], ["03"]]
    assert queue.bodies() == numbered(5)
    first, second = queue.delays
    assert 0 < first < second


@pytest.mark.parametrize("workers", [1, 8])
def test_messages_that_keep_failing_raise(queue: Queue, workers: int) -> None:
    queue.failures = {"07": 5}

    with pytest.raises(MessageSendError, match="InternalError"):
        queue.sender(workers).send_messages(OutgoingMessage(body) for body in numbered(25))

    assert sum("07" in request for request in queue.requests) == 5
    assert len(queue.delays) == 4


def test_delay_and_attributes_arrive(queue: Queue) -> None:
    queue.sender().send_messages(
        [
            OutgoingMessage("now", attributes={"reason": "bad", "line": "3"}),
            OutgoingMessage("later", delay_seconds=900),
        ]
    )

    [message] = queue.received()
    assert message["Body"] == "now"
    assert message["MessageAttributes"] == {
        "reason": {"DataType": "String", "StringValue": "bad"},
        "line": {"DataType": "String", "StringValue": "3"},
    }
    counts = queue.client.get_queue_attributes(QueueUrl=queue.url, AttributeNames=["All"])
    assert counts["Attributes"]["ApproximateNumberOfMessagesDelayed"] == "1"


def test_a_delay_over_the_limit_is_shortened(queue: Queue) -> None:
    messages = [
        OutgoingMessage("now"),
        OutgoingMessage("longest", delay_seconds=900),
        OutgoingMessage("longer", delay_seconds=901),
    ]

    queue.sender().send_messages(messages)

    assert queue.delay_seconds == {"now": 0, "longest": 900, "longer": 900}


@pytest.mark.parametrize(
    "make",
    [
        build_dynamodb_client,
        build_sqs_client,
        build_s3_client,
        build_cloudformation_client,
        build_cloudwatch_client,
        build_logs_client,
        build_tagging_client,
    ],
)
def test_a_client_for_aws_gives_up_on_a_stuck_connection_quickly(make: Any) -> None:
    config = make().meta.config

    assert (config.connect_timeout, config.read_timeout) == (2, 5)
    assert config.retries == {"mode": "standard", "total_max_attempts": 5}
    assert config.max_pool_connections == 32


def test_the_client_that_uploads_has_time_for_a_slow_line() -> None:
    config: Any = build_upload_client().meta.config

    # The first limit also holds for every piece of a file that is sent.
    assert (config.connect_timeout, config.read_timeout) == (60, 60)
    assert config.retries == {"mode": "standard", "total_max_attempts": 5}


@pytest.mark.db
def test_dynamodb_local_is_reached_beside_the_imitation(queue: Queue) -> None:
    local = build_local_dynamodb_client()

    with temporary_table(local) as name:
        # The server itself answers for the table, and a client for AWS stays inside the process.
        assert local.describe_table(TableName=name)["Table"]["TableStatus"] == "ACTIVE"
        assert name in local.list_tables()["TableNames"]
        assert "amazonaws.com/123456789012/" in queue.url
        assert name not in build_dynamodb_client().list_tables()["TableNames"]
