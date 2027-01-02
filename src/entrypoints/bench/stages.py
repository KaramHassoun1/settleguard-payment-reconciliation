"""What the stages of a run share: recording and closing a window, and timing both."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import batched
from typing import NamedTuple

from domain.models.events import WindowClosedEvent
from domain.models.fact import Fact
from domain.models.message import OutgoingMessage
from domain.models.message_codec import part_from_json
from domain.ports.fact_recorder_port import FactRecorderPort
from domain.ports.message_sender_port import MessageSenderPort
from domain.services.fact_posting_service import FactPostingService
from domain.services.fact_recording_service import FactRecordingService
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.payment_reconciliation_service import PaymentReconciliationService
from domain.services.window_closing_in_parts_service import WindowClosingInPartsService
from domain.services.window_closing_service import WindowClosingService
from domain.services.window_part_posting_service import WindowPartPostingService
from entrypoints.bench.wiring import BenchStores

# Threads that write facts, and threads that post. Each of those writes is a transaction.
WORKERS = 8
PROGRESS_SECONDS = 10


class ProgressCounter:
    """A count that many threads add to."""

    def __init__(self) -> None:
        self.value = 0
        self._lock = threading.Lock()

    def add(self) -> None:
        with self._lock:
            self.value += 1


class Timer:
    seconds = 0.0


@contextmanager
def stage(
    name: str, tally: ProgressCounter | None = None, total: int | None = None
) -> Iterator[Timer]:
    """Time the block, and say on stderr how far it has got while it runs."""
    timer, finished = Timer(), threading.Event()
    start = time.perf_counter()

    def progress() -> str:
        if tally is None:
            return ""
        return f" {tally.value:,}" if total is None else f" {tally.value:,} of {total:,}"

    def report() -> None:
        while not finished.wait(PROGRESS_SECONDS):
            elapsed = time.perf_counter() - start
            print(f"{name}:{progress()} after {elapsed:.0f}s", file=sys.stderr, flush=True)

    print(f"{name}: started", file=sys.stderr, flush=True)
    reporter = threading.Thread(target=report, daemon=True)
    reporter.start()
    try:
        yield timer
        timer.seconds = time.perf_counter() - start
    finally:
        finished.set()
        reporter.join()


def record(fact_recorder_port: FactRecorderPort, window_id: str, events: Sequence[Fact]) -> float:
    """Record the facts of a new window, and return the seconds it took."""
    recorded = ProgressCounter()
    fact_recording_service = FactRecordingService(fact_recorder_port)
    with (
        stage(f"record {window_id}", recorded, len(events)) as timer,
        ThreadPoolExecutor(WORKERS) as pool,
    ):
        # In batches, so that little is left to cancel after a failure or Ctrl-C.
        for batch in batched(events, 1000, strict=False):
            for _ in pool.map(fact_recording_service.record_fact, batch):
                recorded.add()
    return timer.seconds


class MessageOutbox(MessageSenderPort):
    """Keeps the messages that are sent, in place of a queue."""

    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        self.messages.extend(messages)


class PostingTimes(NamedTuple):
    """The seconds of each step that a function on AWS does in one call."""

    # Closing the window, up to the messages for its parts.
    close: float
    parts: list[float]


def close(
    stores: BenchStores, event: WindowClosedEvent, facts_per_part: int | None
) -> PostingTimes:
    """Reconcile the window, and return what each step took, if it went in parts.

    A part that is already posted is not sent again, so a second close may post nothing.
    """
    facts, ledger, calendar = stores
    payment_reconciliation_service = PaymentReconciliationService(
        payment_card_port=ledger, early_row_port=ledger, exception_writer_port=ledger
    )
    overdue_payment_service = OverduePaymentService(payment_card_port=ledger)
    # No day has started when a window is closed, so nothing is overdue.
    fact_posting_service = FactPostingService(
        payment_reconciliation_service, overdue_payment_service, calendar, workers=WORKERS
    )
    outbox = MessageOutbox()
    close_seconds = 0.0
    if facts_per_part is None:
        window_closing_service = WindowClosingService(
            window_state_port=facts,
            fact_reader_port=facts,
            window_part_progress_port=facts,
            fact_posting_service=fact_posting_service,
        )
        closed = window_closing_service.close_window(event)
    else:
        window_closing_in_parts_service = WindowClosingInPartsService(
            window_state_port=facts,
            window_part_progress_port=facts,
            part_sender_port=outbox,
            facts_per_part=facts_per_part,
        )
        start = time.perf_counter()
        closed = window_closing_in_parts_service.close_window(event)
        close_seconds = time.perf_counter() - start
    if not closed:
        raise RuntimeError(f"window {event.window_id} is missing facts that were recorded")
    window_part_posting_service = WindowPartPostingService(
        window_state_port=facts,
        fact_reader_port=facts,
        window_part_progress_port=facts,
        fact_posting_service=fact_posting_service,
    )
    seconds = []
    for message in outbox.messages:
        # Decoded from the message, so that the part is posted with only what the message carries.
        part = part_from_json(message.body)
        start = time.perf_counter()
        window_part_posting_service.post_part(part)
        seconds.append(time.perf_counter() - start)
    return PostingTimes(close_seconds, seconds)
