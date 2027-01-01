"""A worker that kills itself on the nth call of one hook, for the crash proof.

    python crash_worker.py <queue_path> <table> <crash_point> <nth>

The crash point is "before_post", "after_post", "before_ack", or "none" to run to the end.
"""

import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from adapters.dynamodb.calendar import DynamoCalendar
from adapters.dynamodb.client import make_client
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from adapters.dynamodb.notices import DynamoNotices
from adapters.sqlite.queue import SqliteQueue
from application.use_cases.close_window import CloseWindow
from application.use_cases.drain_queue import DrainQueue
from application.use_cases.flag_payment import FlagPayment
from application.use_cases.flag_section import FlagSection
from application.use_cases.handle_event import HandleEvent
from application.use_cases.post_facts import PostFacts
from application.use_cases.reconcile_payment import ReconcilePayment
from application.use_cases.record_fact import RecordFact
from application.use_cases.record_notice import RecordNotice
from application.use_cases.start_day import StartDay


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
    facts, ledger = DynamoFactStore(client, table), DynamoLedger(client, table, crash)
    calendar, flag = DynamoCalendar(client, table), FlagPayment(ledger)
    # One thread, so that the nth call is the same write on every run.
    post_facts = PostFacts(ReconcilePayment(ledger, ledger, ledger), flag, calendar, workers=1)
    close_window = CloseWindow(facts, facts, facts, post_facts)
    start_day = StartDay(calendar, FlagSection(ledger, flag, workers=1))
    record_notice = RecordNotice(DynamoNotices(client, table))
    handle_event = HandleEvent(RecordFact(facts), record_notice, close_window, start_day)
    with closing(SqliteQueue(queue_path)) as queue:
        DrainQueue(queue, handle_event, crash)()


if __name__ == "__main__":
    queue_path, table, crash_point, nth = sys.argv[1:]
    main(Path(queue_path), table, crash_point, int(nth))
