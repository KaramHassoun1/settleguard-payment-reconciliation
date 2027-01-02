from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing
from itertools import count
from pathlib import Path

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import Event
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from tests.conftest import temporary_table
from tests.proofs.books import Books, Run, deliver, dynamo_books, memory_books


@pytest.fixture(params=["memory", pytest.param("dynamodb", marks=pytest.mark.db)])
def new_books(request: pytest.FixtureRequest) -> Iterator[Callable[[], Books]]:
    if request.param == "memory":
        yield memory_books
        return
    client: DynamoDBClient = request.getfixturevalue("client")
    with ExitStack() as tables:
        yield lambda: dynamo_books(client, tables.enter_context(temporary_table(client)))


@pytest.fixture
def run(tmp_path: Path) -> Run:
    """Deliver through a fresh durable queue."""
    numbers = count()

    def run(books: Books, events: Sequence[Event]) -> str:
        with closing(MessageSqliteAdapter(tmp_path / f"queue-{next(numbers)}.db")) as queue:
            return deliver(books, queue, events)

    return run
