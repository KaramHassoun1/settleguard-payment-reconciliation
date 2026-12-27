"""What every MessageQueue must do, run against each implementation."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from settleguard.adapters.sqlite.queue import SqliteQueue
from settleguard.application.ports import Message, MessageQueue
from tests.fakes import InMemoryQueue


@pytest.fixture(params=["memory", "sqlite"])
def queue(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[MessageQueue]:
    if request.param == "memory":
        yield InMemoryQueue()
        return
    with closing(SqliteQueue(tmp_path / "queue.db")) as queue:
        yield queue


def take(queue: MessageQueue) -> Message:
    message = queue.receive()
    assert message is not None
    return message


def test_messages_arrive_in_the_order_they_were_sent(queue: MessageQueue) -> None:
    queue.send(["a", "b"])
    queue.send(iter(["c"]))

    received = [take(queue) for _ in range(3)]

    assert [message.body for message in received] == ["a", "b", "c"]
    assert [message.receives for message in received] == [1, 1, 1]
    assert len({message.id for message in received}) == 3
    assert queue.receive() is None


def test_a_received_message_is_pending_until_acknowledged(queue: MessageQueue) -> None:
    queue.send(["a"])
    message = take(queue)

    assert queue.receive() is None
    assert queue.pending() == 1
    queue.ack(message.id)
    assert queue.pending() == 0


def test_requeue_moves_a_message_to_the_back(queue: MessageQueue) -> None:
    queue.send(["a", "b"])
    queue.requeue(take(queue).id)

    assert take(queue).body == "b"
    again = take(queue)
    assert (again.body, again.receives) == ("a", 2)


def test_a_dead_lettered_message_is_not_delivered_again(queue: MessageQueue) -> None:
    queue.send(["a", "b"])

    queue.dead_letter(take(queue).id, "broken")

    assert queue.pending() == 1
    assert take(queue).body == "b"
    assert queue.receive() is None
