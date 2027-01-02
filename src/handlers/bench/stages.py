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

from domain.models.codec import part_from_json
from domain.models.events import WindowClosed
from domain.models.facts import Fact
from domain.models.messages import OutgoingMessage
from domain.ports.facts import FactRecorder
from domain.ports.queues import MessageSender
from domain.services.close_in_parts import CloseInParts
from domain.services.close_window import CloseWindow
from domain.services.flag_payment import FlagPayment
from domain.services.post_facts import PostFacts
from domain.services.post_part import PostPart
from domain.services.reconcile_payment import ReconcilePayment
from domain.services.record_fact import RecordFact
from handlers.bench.wiring import Stores

# Threads that write facts, and threads that post. Each of those writes is a transaction.
WORKERS = 8
PROGRESS_SECONDS = 10


class Tally:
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
def stage(name: str, tally: Tally | None = None, total: int | None = None) -> Iterator[Timer]:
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


def record(facts: FactRecorder, window_id: str, events: Sequence[Fact]) -> float:
    """Record the facts of a new window, and return the seconds it took."""
    recorded = Tally()
    record_fact = RecordFact(facts)
    with (
        stage(f"record {window_id}", recorded, len(events)) as timer,
        ThreadPoolExecutor(WORKERS) as pool,
    ):
        # In batches, so that little is left to cancel after a failure or Ctrl-C.
        for batch in batched(events, 1000, strict=False):
            for _ in pool.map(record_fact, batch):
                recorded.add()
    return timer.seconds


class Outbox(MessageSender):
    """Keeps the messages that are sent, in place of a queue."""

    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        self.messages.extend(messages)


class Times(NamedTuple):
    """The seconds of each step that a function on AWS does in one call."""

    # Closing the window, up to the messages for its parts.
    close: float
    parts: list[float]


def close(stores: Stores, event: WindowClosed, facts_per_part: int | None) -> Times:
    """Reconcile the window, and return what each step took, if it went in parts.

    A part that is already posted is not sent again, so a second close may post nothing.
    """
    facts, ledger, calendar = stores
    reconcile = ReconcilePayment(cards=ledger, rows=ledger, exceptions=ledger)
    flag = FlagPayment(cards=ledger)
    # No day has started when a window is closed, so nothing is overdue.
    post_facts = PostFacts(reconcile, flag, calendar, workers=WORKERS)
    outbox = Outbox()
    close_seconds = 0.0
    if facts_per_part is None:
        close_window = CloseWindow(
            windows=facts, facts=facts, progress=facts, post_facts=post_facts
        )
        closed = close_window(event)
    else:
        close_in_parts = CloseInParts(
            windows=facts, progress=facts, parts=outbox, facts_per_part=facts_per_part
        )
        start = time.perf_counter()
        closed = close_in_parts(event)
        close_seconds = time.perf_counter() - start
    if not closed:
        raise RuntimeError(f"window {event.window_id} is missing facts that were recorded")
    post_part = PostPart(windows=facts, facts=facts, progress=facts, post_facts=post_facts)
    seconds = []
    for message in outbox.messages:
        # Decoded from the message, so that the part is posted with only what the message carries.
        part = part_from_json(message.body)
        start = time.perf_counter()
        post_part(part)
        seconds.append(time.perf_counter() - start)
    return Times(close_seconds, seconds)
