"""A worker killed with SIGKILL and started again gives the same ledger, and never posts twice.

The kill is real: no exception handler, `finally` block or connection close runs in the worker.
"""

import random
import signal
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Literal, NamedTuple

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.adapters.sqlite.queue import SqliteQueue
from settleguard.application.codec import to_json
from settleguard.application.worker import DrainReport, drain
from settleguard.domain.journal import trial_balance
from settleguard.synthetic.generator import generate
from tests.conftest import temporary_table
from tests.fakes import digest_of

pytestmark = pytest.mark.db

DATA = generate(5, 30)
WORKER = Path(__file__).with_name("crash_worker.py")
# Far above what a run takes, so that only a hung worker reaches it.
WORKER_TIMEOUT_SECONDS = 15


class Reference(NamedTuple):
    """What a run that was never killed leaves behind."""

    digest: str
    entry_count: int
    hook_calls: Counter[str]


def fill_queue(path: Path) -> None:
    """Every event of the data set, in the same shuffled order each time."""
    events = DATA.events()
    random.Random(0).shuffle(events)
    with closing(SqliteQueue(path)) as queue:
        queue.send(map(to_json, events))


@pytest.fixture(scope="module")
def reference(client: DynamoDBClient, tmp_path_factory: pytest.TempPathFactory) -> Reference:
    path = tmp_path_factory.mktemp("reference") / "queue.db"
    fill_queue(path)
    hook_calls: Counter[str] = Counter()

    def count(point: str) -> None:
        hook_calls[point] += 1

    with temporary_table(client) as table, closing(SqliteQueue(path)) as queue:
        ledger = DynamoLedger(client, table, count)
        report = drain(queue, DynamoFactStore(client, table), ledger, workers=1, hook=count)

        assert report == DrainReport(processed=len(DATA.events()), dead_lettered=0, waiting=0)
        assert set(ledger.exceptions()) == DATA.answer_key
        entries = ledger.entries()
        # The generator repeats no reference, so every capture posts.
        assert Counter(entry.kind for entry in entries)["capture"] == len(DATA.captures)
        return Reference(digest_of(ledger), len(entries), hook_calls)


@pytest.fixture
def queue_path(tmp_path: Path) -> Path:
    path = tmp_path / "queue.db"
    fill_queue(path)
    return path


@pytest.fixture
def ledger(client: DynamoDBClient, table_name: str) -> DynamoLedger:
    """Reads what the workers have written."""
    return DynamoLedger(client, table_name)


def run_worker(
    queue_path: Path, table: str, point: str, nth: int
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(WORKER), str(queue_path), table, point, str(nth)]
    try:
        return subprocess.run(
            command, capture_output=True, text=True, timeout=WORKER_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"worker hung at {point} {nth}; stderr: {error.stderr!r}")


def kill_worker(queue_path: Path, table: str, point: str, nth: int) -> None:
    worker = run_worker(queue_path, table, point, nth)
    # Exactly this code, so that a worker which merely failed does not count as killed.
    assert worker.returncode == -signal.SIGKILL, worker.stderr


def stored_messages(queue_path: Path) -> Counter[str]:
    """Messages by state, read from the file itself.

    Opening it as a SqliteQueue would release the message that the killed worker held.
    """
    with closing(sqlite3.connect(queue_path)) as connection:
        states = connection.execute("SELECT in_flight FROM messages").fetchall()
    return Counter("in flight" if in_flight else "waiting" for (in_flight,) in states)


def finish_and_check(
    queue_path: Path, table: str, ledger: DynamoLedger, reference: Reference
) -> None:
    """Start a worker that is left alone, and check that nothing was lost or posted twice."""
    worker = run_worker(queue_path, table, "none", 0)
    assert worker.returncode == 0, worker.stderr

    entries = ledger.entries()
    # Before the digest, so that a double post is reported as one.
    assert len(entries) == reference.entry_count
    assert digest_of(ledger) == reference.digest
    assert set(ledger.exceptions()) == DATA.answer_key

    with closing(SqliteQueue(queue_path)) as queue:
        assert queue.pending() == 0
        assert queue.dead_letters() == []

    totals: defaultdict[str, int] = defaultdict(int)
    for (_, currency), balance in trial_balance(entries).items():
        totals[currency] += balance
    assert not any(totals.values()), totals

    settlements = Counter(entry.payment_ref for entry in entries if entry.kind == "settlement")
    assert max(settlements.values()) == 1


@pytest.mark.parametrize("point", ["before_post", "after_post", "before_ack"])
@pytest.mark.parametrize("nth", [1, 7, "last"])
def test_kill_then_restart_gives_the_same_ledger(
    point: str,
    nth: int | Literal["last"],
    queue_path: Path,
    table_name: str,
    ledger: DynamoLedger,
    reference: Reference,
) -> None:
    call = reference.hook_calls[point] if nth == "last" else nth

    kill_worker(queue_path, table_name, point, call)

    # The kill landed where it claims to, and what was written before it survived.
    written = {"before_post": call - 1, "after_post": call}
    if point in written:
        assert len(ledger.entries()) == written[point]
    else:
        # The message that was just handled is still there, and every one before it is gone.
        waiting = len(DATA.events()) - call
        assert stored_messages(queue_path) == Counter({"in flight": 1, "waiting": waiting})
    finish_and_check(queue_path, table_name, ledger, reference)


def test_repeated_kills_give_the_same_ledger(
    queue_path: Path, table_name: str, ledger: DynamoLedger, reference: Reference
) -> None:
    written = 0
    for nth in (1, 2, 3):
        kill_worker(queue_path, table_name, "after_post", nth)
        # Only new writes reach the hook, so each restart gets this much further.
        written += nth
        assert len(ledger.entries()) == written

    finish_and_check(queue_path, table_name, ledger, reference)
