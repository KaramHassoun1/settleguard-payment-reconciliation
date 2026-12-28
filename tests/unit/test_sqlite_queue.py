"""What the SQLite queue keeps in its file."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from settleguard.adapters.sqlite.queue import SqliteQueue


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "queue.db"


def bodies(queue: SqliteQueue) -> list[str]:
    return [message.body for message in iter(queue.receive, None)]


def test_an_unacknowledged_message_returns_after_reopening(path: Path) -> None:
    with closing(SqliteQueue(path)) as queue:
        queue.send(["a", "b"])
        queue.receive()

    with closing(SqliteQueue(path)) as queue:
        message = queue.receive()

    assert message is not None
    assert (message.body, message.receives) == ("a", 2)


def test_acknowledged_and_dead_lettered_messages_stay_gone(path: Path) -> None:
    with closing(SqliteQueue(path)) as queue:
        queue.send(["a", "b", "c"])
        first, second = queue.receive(), queue.receive()
        assert first is not None
        assert second is not None
        queue.ack(first.id)
        queue.dead_letter(second.id, "broken")

    with closing(SqliteQueue(path)) as queue:
        assert queue.pending() == 1
        assert bodies(queue) == ["c"]
        assert queue.dead_letters() == [("b", "broken")]


def test_the_order_after_a_requeue_survives_reopening(path: Path) -> None:
    with closing(SqliteQueue(path)) as queue:
        queue.send(["a", "b"])
        message = queue.receive()
        assert message is not None
        queue.requeue(message.id)

    with closing(SqliteQueue(path)) as queue:
        assert bodies(queue) == ["b", "a"]


def test_the_id_of_an_acknowledged_message_is_not_reused(path: Path) -> None:
    with closing(SqliteQueue(path)) as queue:
        queue.send(["a"])
        first = queue.receive()
        assert first is not None
        queue.ack(first.id)
        queue.send(["b"])
        second = queue.receive()

    assert second is not None
    assert second.id != first.id


def test_a_send_that_fails_part_way_stores_nothing(path: Path) -> None:
    def failing() -> Iterator[str]:
        yield "a"
        raise OSError("source lost")

    with closing(SqliteQueue(path)) as queue:
        with pytest.raises(OSError):
            queue.send(failing())

        assert queue.pending() == 0
        queue.send(["b"])
        assert bodies(queue) == ["b"]
