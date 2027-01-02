"""Running a worker process that kills itself, for the crash proofs."""

import signal
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from domain.models.journal_entry import JournalEntry, calculate_trial_balance

# The repository root, from which a worker can import the tests package.
_ROOT = Path(__file__).parents[2]
# Far above what a run takes, so that only a hung worker reaches it.
_TIMEOUT_SECONDS = 15


def run_worker(arguments: Sequence[object]) -> subprocess.CompletedProcess[str]:
    """Run Python with the arguments in a process of its own. A hang fails the test."""
    command = [sys.executable, *map(str, arguments)]
    try:
        return subprocess.run(
            command, cwd=_ROOT, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"worker hung: {command[1:]}; stderr: {error.stderr!r}")


def kill_worker(arguments: Sequence[object]) -> None:
    worker = run_worker(arguments)
    # Exactly this code, so that a worker which merely failed does not count as killed.
    assert worker.returncode == -signal.SIGKILL, worker.stderr


def stored_messages(queue_path: Path) -> Counter[str]:
    """Messages of a MessageSqliteAdapter by state, read from the file itself.

    Opening it as a MessageSqliteAdapter would release the message that the killed worker held.
    """
    with closing(sqlite3.connect(queue_path)) as connection:
        states = connection.execute("SELECT in_flight FROM messages").fetchall()
    return Counter("in flight" if in_flight else "waiting" for (in_flight,) in states)


def assert_balanced_and_settled_once(entries: list[JournalEntry]) -> None:
    totals: defaultdict[str, int] = defaultdict(int)
    for (_, currency), balance in calculate_trial_balance(entries).items():
        totals[currency] += balance
    assert not any(totals.values()), totals

    settlements = Counter(entry.payment_ref for entry in entries if entry.kind == "settlement")
    assert max(settlements.values()) == 1
