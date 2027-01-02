"""What every MessageQueuePort must do, run against each implementation."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from domain.models.message import ReceivedMessage
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from tests.fakes import MessageQueueInMemoryAdapter, Queue


@pytest.fixture(params=["memory", "sqlite"])
def queue(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Queue]:
    if request.param == "memory":
        yield MessageQueueInMemoryAdapter()
        return
    with closing(MessageSqliteAdapter(tmp_path / "queue.db")) as queue:
        yield queue


def take(queue: Queue) -> ReceivedMessage:
    message = queue.receive_message()
    assert message is not None
    return message


def test_messages_arrive_in_the_order_they_were_sent(queue: Queue) -> None:
    queue.send(["a", "b"])
    queue.send(iter(["c"]))

    received = [take(queue) for _ in range(3)]

    assert [message.body for message in received] == ["a", "b", "c"]
    assert [message.receives for message in received] == [1, 1, 1]
    assert len({message.id for message in received}) == 3
    assert queue.receive_message() is None


def test_a_received_message_is_pending_until_acknowledged(queue: Queue) -> None:
    queue.send(["a"])
    message = take(queue)

    assert queue.receive_message() is None
    assert queue.pending() == 1
    queue.acknowledge_message(message.id)
    assert queue.pending() == 0


def test_requeue_moves_a_message_to_the_back(queue: Queue) -> None:
    queue.send(["a", "b"])
    queue.requeue_message(take(queue).id)

    assert take(queue).body == "b"
    again = take(queue)
    assert (again.body, again.receives) == ("a", 2)


def test_a_dead_lettered_message_is_not_delivered_again(queue: Queue) -> None:
    queue.send(["a", "b"])

    queue.set_message_aside(take(queue).id, "broken")

    assert queue.pending() == 1
    assert take(queue).body == "b"
    assert queue.receive_message() is None
