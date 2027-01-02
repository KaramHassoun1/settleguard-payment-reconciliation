"""A worker that kills itself on the nth call of one hook, for the crash proof.

    python crash_worker.py <queue_path> <table> <crash_point> <nth>

The crash point is "before_post", "after_post", "before_ack", or "none" to run to the end.
"""

import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from domain.services.day_start_service import DayStartService
from domain.services.event_handling_service import EventHandlingService
from domain.services.fact_posting_service import FactPostingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.overdue_section_service import OverdueSectionService
from domain.services.payment_reconciliation_service import PaymentReconciliationService
from domain.services.queue_draining_service import QueueDrainingService
from domain.services.window_closing_service import WindowClosingService
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter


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

    client = build_local_dynamodb_client()
    facts, ledger = FactDynamoDbAdapter(client, table), LedgerDynamoDbAdapter(client, table, crash)
    calendar = CalendarDynamoDbAdapter(client, table)
    overdue_payment_service = OverduePaymentService(ledger)
    # One thread, so that the nth call is the same write on every run.
    fact_posting_service = FactPostingService(
        PaymentReconciliationService(ledger, ledger, ledger),
        overdue_payment_service,
        calendar,
        workers=1,
    )
    window_closing_service = WindowClosingService(facts, facts, facts, fact_posting_service)
    day_start_service = DayStartService(
        calendar, OverdueSectionService(ledger, overdue_payment_service, workers=1)
    )
    notice_recording_service = NoticeRecordingService(NoticeDynamoDbAdapter(client, table))
    event_handling_service = EventHandlingService(
        FactRecordingService(facts),
        notice_recording_service,
        window_closing_service.close_window,
        day_start_service.start_day,
    )
    with closing(MessageSqliteAdapter(queue_path)) as queue:
        QueueDrainingService(queue, event_handling_service, crash).drain_queue()


if __name__ == "__main__":
    queue_path, table, crash_point, nth = sys.argv[1:]
    main(Path(queue_path), table, crash_point, int(nth))
