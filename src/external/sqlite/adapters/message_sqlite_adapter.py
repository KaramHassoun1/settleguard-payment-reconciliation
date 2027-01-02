"""A queue in one SQLite file, so that it outlives the process that consumes it."""

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from domain.models.message import ReceivedMessage
from domain.ports.message_queue_port import MessageQueuePort

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    -- AUTOINCREMENT, so that the ID of a removed message is never given to another one.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL,
    position INTEGER NOT NULL UNIQUE,
    receives INTEGER NOT NULL DEFAULT 0,
    in_flight INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY,
    body TEXT NOT NULL,
    error TEXT NOT NULL
);
"""

_BACK = "(SELECT coalesce(max(position), 0) + 1 FROM messages)"


class MessageSqliteAdapter(MessageQueuePort):
    """For one consumer process at a time.

    Opening the file makes every message that was not released available again, which would
    take messages away from a second consumer that was still running.
    """

    def __init__(self, path: Path) -> None:
        # Autocommit, so each statement is durable on its own unless a transaction is opened.
        self._connection = sqlite3.connect(path, autocommit=True)
        # A commit survives the death of the process. Only a power cut could undo one.
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = NORMAL")
        self._connection.executescript(_SCHEMA)
        self._connection.execute("UPDATE messages SET in_flight = 0 WHERE in_flight = 1")

    def close(self) -> None:
        self._connection.close()

    def send(self, bodies: Iterable[str]) -> None:
        """Add the messages to the back, all or none."""
        with self._transaction():
            self._connection.executemany(
                f"INSERT INTO messages (body, position) VALUES (?, {_BACK})",  # noqa: S608 - _BACK is a constant
                ((body,) for body in bodies),
            )

    def receive_message(self) -> ReceivedMessage | None:
        # fetchall runs the statement to its end, which is what commits it.
        found = self._connection.execute(
            "UPDATE messages SET in_flight = 1, receives = receives + 1 "
            "WHERE id = (SELECT id FROM messages WHERE in_flight = 0 ORDER BY position LIMIT 1) "
            "RETURNING id, body, receives"
        ).fetchall()
        if not found:
            return None
        id, body, receives = found[0]
        return ReceivedMessage(str(id), body, receives)

    def acknowledge_message(self, id: str) -> None:
        self._connection.execute("DELETE FROM messages WHERE id = ?", (id,))

    def requeue_message(self, id: str) -> None:
        self._connection.execute(
            f"UPDATE messages SET in_flight = 0, position = {_BACK} WHERE id = ?",  # noqa: S608 - _BACK is a constant
            (id,),
        )

    def set_message_aside(self, id: str, error: str) -> None:
        with self._transaction():
            self._connection.execute(
                "INSERT INTO dead_letters (body, error) SELECT body, ? FROM messages WHERE id = ?",
                (error, id),
            )
            self.acknowledge_message(id)

    def pending(self) -> int:
        """How many messages are waiting or in flight."""
        count: int = self._connection.execute("SELECT count(*) FROM messages").fetchone()[0]
        return count

    def dead_letters(self) -> list[tuple[str, str]]:
        """Body and error of each, oldest first."""
        return self._connection.execute(
            "SELECT body, error FROM dead_letters ORDER BY id"
        ).fetchall()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")
