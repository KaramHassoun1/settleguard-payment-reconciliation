"""A worker that kills itself on the nth call of one hook, for the crash proof.

    python crash_worker.py <queue_path> <table> <crash_point> <nth>

The crash point is "before_post", "after_post", "before_ack", or "none" to run to the end.
"""

import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from settleguard.adapters.dynamodb.client import make_client
from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.adapters.sqlite.queue import SqliteQueue
from settleguard.application.worker import drain


def main(queue_path: Path, table: str, crash_point: str, nth: int) -> None:
    calls = 0

    def crash(point: str) -> None:
        nonlocal calls
        if point != crash_point:
            return
        calls += 1
        if calls == nth:
            # SIGKILL cannot be caught, so no cleanup of any kind runs.
            os.kill(os.getpid(), signal.SIGKILL)

    client = make_client()
    with closing(SqliteQueue(queue_path)) as queue:
        ledger = DynamoLedger(client, table, crash)
        # One thread, so that the nth call is the same write on every run.
        drain(queue, DynamoFactStore(client, table), ledger, workers=1, hook=crash)


if __name__ == "__main__":
    queue_path, table, crash_point, nth = sys.argv[1:]
    main(Path(queue_path), table, crash_point, int(nth))
