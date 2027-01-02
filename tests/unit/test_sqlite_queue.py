"""What the SQLite queue keeps in its file."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "queue.db"


def bodies(queue: MessageSqliteAdapter) -> list[str]:
    return [message.body for message in iter(queue.receive_message, None)]


def test_an_unacknowledged_message_returns_after_reopening(path: Path) -> None:
    with closing(MessageSqliteAdapter(path)) as queue:
        queue.send(["a", "b"])
        queue.receive_message()

    with closing(MessageSqliteAdapter(path)) as queue:
        message = queue.receive_message()

    assert message is not None
    assert (message.body, message.receives) == ("a", 2)


def test_acknowledged_and_dead_lettered_messages_stay_gone(path: Path) -> None:
    with closing(MessageSqliteAdapter(path)) as queue:
        queue.send(["a", "b", "c"])
        first, second = queue.receive_message(), queue.receive_message()
        assert first is not None
        assert second is not None
        queue.acknowledge_message(first.id)
        queue.set_message_aside(second.id, "broken")

    with closing(MessageSqliteAdapter(path)) as queue:
        assert queue.pending() == 1
        assert bodies(queue) == ["c"]
        assert queue.dead_letters() == [("b", "broken")]


def test_the_order_after_a_requeue_survives_reopening(path: Path) -> None:
    with closing(MessageSqliteAdapter(path)) as queue:
        queue.send(["a", "b"])
        message = queue.receive_message()
        assert message is not None
        queue.requeue_message(message.id)

    with closing(MessageSqliteAdapter(path)) as queue:
        assert bodies(queue) == ["b", "a"]


def test_the_id_of_an_acknowledged_message_is_not_reused(path: Path) -> None:
    with closing(MessageSqliteAdapter(path)) as queue:
        queue.send(["a"])
        first = queue.receive_message()
        assert first is not None
        queue.acknowledge_message(first.id)
        queue.send(["b"])
        second = queue.receive_message()

    assert second is not None
    assert second.id != first.id


def test_a_send_that_fails_part_way_stores_nothing(path: Path) -> None:
    def failing() -> Iterator[str]:
        yield "a"
        raise OSError("source lost")

    with closing(MessageSqliteAdapter(path)) as queue:
        with pytest.raises(OSError):
            queue.send(failing())

        assert queue.pending() == 0
        queue.send(["b"])
        assert bodies(queue) == ["b"]
