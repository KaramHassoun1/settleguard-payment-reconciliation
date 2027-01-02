"""A worker killed with SIGKILL and started again gives the same ledger, and never posts twice.

The kill is real: no exception handler, `finally` block or connection close runs in the worker.
"""

import random
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Literal, NamedTuple

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.message_codec import event_to_json
from domain.models.window_part import has_all_parts
from domain.services.queue_draining_service import QueueDrainReport
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from synthetic.generator import generate
from tests.assembly import build_queue_draining_service
from tests.conftest import temporary_table
from tests.fakes import digest_of
from tests.proofs.killing import (
    assert_balanced_and_settled_once,
    kill_worker,
    run_worker,
    stored_messages,
)

pytestmark = pytest.mark.db

DATA = generate(5, 30)
WORKER = Path(__file__).with_name("crash_worker.py")


class Reference(NamedTuple):
    """What a run that was never killed leaves behind."""

    digest: str
    entry_count: int
    hook_calls: Counter[str]


def fill_queue(path: Path) -> None:
    """Every event of the data set, in the same shuffled order each time."""
    events = DATA.events()
    random.Random(0).shuffle(events)
    with closing(MessageSqliteAdapter(path)) as queue:
        queue.send(map(event_to_json, events))


@pytest.fixture(scope="module")
def reference(client: DynamoDBClient, tmp_path_factory: pytest.TempPathFactory) -> Reference:
    path = tmp_path_factory.mktemp("reference") / "queue.db"
    fill_queue(path)
    hook_calls: Counter[str] = Counter()

    def count(point: str) -> None:
        hook_calls[point] += 1

    with temporary_table(client) as table, closing(MessageSqliteAdapter(path)) as queue:
        ledger = LedgerDynamoDbAdapter(client, table, count)
        report = build_queue_draining_service(
            queue, FactDynamoDbAdapter(client, table), ledger, workers=1, hook=count
        ).drain_queue()

        assert report == QueueDrainReport(processed=len(DATA.events()), dead_lettered=0, waiting=0)
        assert set(ledger.list_open_exceptions()) == DATA.answer_key
        entries = ledger.list_entries()
        # The generator repeats no reference, so every capture posts.
        assert Counter(entry.kind for entry in entries)["capture"] == len(DATA.captures)
        return Reference(digest_of(ledger), len(entries), hook_calls)


@pytest.fixture
def queue_path(tmp_path: Path) -> Path:
    path = tmp_path / "queue.db"
    fill_queue(path)
    return path


@pytest.fixture
def ledger(client: DynamoDBClient, table_name: str) -> LedgerDynamoDbAdapter:
    """Reads what the workers have written."""
    return LedgerDynamoDbAdapter(client, table_name)


@pytest.fixture
def facts(client: DynamoDBClient, table_name: str) -> FactDynamoDbAdapter:
    """Says what the workers have recorded as posted."""
    return FactDynamoDbAdapter(client, table_name)


def worker_arguments(queue_path: Path, table: str, point: str, nth: int) -> list[object]:
    return [WORKER, queue_path, table, point, nth]


def finish_and_check(
    queue_path: Path,
    table: str,
    facts: FactDynamoDbAdapter,
    ledger: LedgerDynamoDbAdapter,
    reference: Reference,
) -> None:
    """Start a worker that is left alone, and check that nothing was lost or posted twice."""
    worker = run_worker(worker_arguments(queue_path, table, "none", 0))
    assert worker.returncode == 0, worker.stderr

    entries = ledger.list_entries()
    # Before the digest, so that a double post is reported as one.
    assert len(entries) == reference.entry_count
    assert digest_of(ledger) == reference.digest
    assert set(ledger.list_open_exceptions()) == DATA.answer_key
    assert has_all_parts(facts.list_posted_parts(DATA.close.window_id))

    with closing(MessageSqliteAdapter(queue_path)) as queue:
        assert queue.pending() == 0
        assert queue.dead_letters() == []

    assert_balanced_and_settled_once(entries)


@pytest.mark.parametrize("point", ["before_post", "after_post", "before_ack"])
@pytest.mark.parametrize("nth", [1, 7, "last"])
def test_kill_then_restart_gives_the_same_ledger(
    point: str,
    nth: int | Literal["last"],
    queue_path: Path,
    table_name: str,
    facts: FactDynamoDbAdapter,
    ledger: LedgerDynamoDbAdapter,
    reference: Reference,
) -> None:
    call = reference.hook_calls[point] if nth == "last" else nth

    kill_worker(worker_arguments(queue_path, table_name, point, call))

    # The kill landed where it claims to, and what was written before it survived.
    written = {"before_post": call - 1, "after_post": call}
    if point in written:
        assert len(ledger.list_entries()) == written[point]
        # So nobody takes the window for complete.
        assert not has_all_parts(facts.list_posted_parts(DATA.close.window_id))
    else:
        # The message that was just handled is still there, and every one before it is gone.
        waiting = len(DATA.events()) - call
        assert stored_messages(queue_path) == Counter({"in flight": 1, "waiting": waiting})
    finish_and_check(queue_path, table_name, facts, ledger, reference)


def test_repeated_kills_give_the_same_ledger(
    queue_path: Path,
    table_name: str,
    facts: FactDynamoDbAdapter,
    ledger: LedgerDynamoDbAdapter,
    reference: Reference,
) -> None:
    written = 0
    for nth in (1, 2, 3):
        kill_worker(worker_arguments(queue_path, table_name, "after_post", nth))
        # Only new writes reach the hook, so each restart gets this much further.
        written += nth
        assert len(ledger.list_entries()) == written

    finish_and_check(queue_path, table_name, facts, ledger, reference)
