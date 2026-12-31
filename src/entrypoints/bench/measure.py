"""Runs the stages of a benchmark and times them."""

from __future__ import annotations

import statistics
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import batched, chain
from typing import NamedTuple

from application.codec import part_from_json
from application.parts import require_facts_per_part
from application.ports import FactRecorder, MessageSender, OutgoingMessage
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.close_window import CloseWindow
from application.use_cases.flag_payment import FlagPayment
from application.use_cases.post_facts import PostFacts
from application.use_cases.post_part import PostPart
from application.use_cases.reconcile_payment import ReconcilePayment
from application.use_cases.record_fact import RecordFact
from domain.events import WindowClosed
from domain.matching import ReconException, match
from entrypoints.bench.checks import (
    check_ledger,
    count_double_posts,
    count_expected_entries,
    matches_answer_key,
    waiting_lines,
)
from entrypoints.bench.environment import environment
from entrypoints.bench.report import BenchReport, StageResult
from entrypoints.bench.wiring import Stores, temporary_stores
from synthetic.generator import MIN_ROWS, generate

# Rows of the window that is closed again.
REPEAT_ROWS = 1_000
# Threads that write facts, and threads that post. Each of those writes is a transaction.
WORKERS = 8
MATCH_RUNS = 3
PROGRESS_SECONDS = 10


class _Tally:
    """A count that many threads add to."""

    def __init__(self) -> None:
        self.value = 0
        self._lock = threading.Lock()

    def add(self) -> None:
        with self._lock:
            self.value += 1


class _Timer:
    seconds = 0.0


@contextmanager
def _stage(name: str, tally: _Tally | None = None, total: int | None = None) -> Iterator[_Timer]:
    """Time the block, and say on stderr how far it has got while it runs."""
    timer, finished = _Timer(), threading.Event()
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


def run(rows: int, post_rows: int, seed: int, facts_per_part: int | None = None) -> BenchReport:
    """Generate and match `rows` rows, then record and post a data set of `post_rows` rows.

    With `facts_per_part`, the windows are closed in parts of about that many facts.
    """
    check_sizes(rows, post_rows, facts_per_part)
    run_date = datetime.now(UTC).date().isoformat()
    start = time.perf_counter()
    repeat_rows = min(REPEAT_ROWS, post_rows)
    posted = _Tally()
    with temporary_stores(posted.add) as stores:
        facts, ledger, _ = stores
        matching_ok, matching = _match_all(rows, seed)

        # Closed again first, while the table is small, so that counting the entries is quick.
        # A window uses at most 2 * rows references, so starting above the sample's shares none.
        repeat = _record_window(facts, seed, repeat_rows, "repeat", first_ref=1 + 2 * post_rows)
        with _stage("close the repeat window again"):
            _close(stores, repeat.close, facts_per_part)
            before = len(ledger.entries())
            posted.value = 0
            _close(stores, repeat.close, facts_per_part)
            if facts_per_part is not None:
                # Parts recorded as posted are not sent again, so only a close in one go makes
                # the ledger refuse every entry a second time.
                _close(stores, repeat.close, None)
            repeat_entries = len(ledger.entries())
            double_posts = count_double_posts(posted.value, before, repeat_entries)

        sample = _record_window(facts, seed, post_rows, "sample", first_ref=1)
        posted.value = 0
        with _stage("post", posted) as timer:
            times = _close(stores, sample.close, facts_per_part)
        post = StageResult(post_rows, posted.value, "entries", timer.seconds)

        with _stage("check the ledger"):
            checked = check_ledger(
                ledger,
                answer_key=sample.answer_key | repeat.answer_key,
                waiting=sample.waiting | repeat.waiting,
                earlier_entries=repeat_entries,
                expected_entries=sample.expected_entries,
            )

    return BenchReport(
        rows=rows,
        post_rows=post_rows,
        seed=seed,
        workers=WORKERS,
        facts_per_part=facts_per_part,
        close_in_parts_seconds=times.close,
        parts=len(times.parts),
        slowest_part_seconds=max(times.parts, default=0.0),
        repeat_rows=repeat_rows,
        match_runs=MATCH_RUNS,
        run_date=run_date,
        total_seconds=time.perf_counter() - start,
        stages={**matching, "record": sample.stage, "post": post},
        answer_key_ok=matching_ok and checked.answer_key_ok,
        trial_balance_ok=checked.trial_balance_ok,
        double_posts=double_posts,
        expected_entries=sample.expected_entries,
        posted_entries=checked.posted_entries,
        all_entries_posted=checked.all_entries_posted,
        environment=environment(),
    )


def check_sizes(rows: int, post_rows: int, facts_per_part: int | None) -> None:
    if not MIN_ROWS <= post_rows <= rows:
        raise ValueError(f"post_rows must be between {MIN_ROWS} and rows ({rows}): {post_rows}")
    if facts_per_part is not None:
        require_facts_per_part(facts_per_part)


def _match_all(rows: int, seed: int) -> tuple[bool, dict[str, StageResult]]:
    """Whether matching agrees with the answer key, and the timings of both stages.

    A function of its own so that the data set is released before the next one is built.
    """
    with _stage("generate") as generating:
        data = generate(seed, rows)

    seconds = []
    agrees = True
    with _stage("match"):
        for _ in range(MATCH_RUNS):
            start = time.perf_counter()
            result = match(data.captures, data.rows)
            seconds.append(time.perf_counter() - start)
            agrees = agrees and matches_answer_key(result, data)

    return agrees, {
        "generate": StageResult(rows, rows, "rows", generating.seconds),
        "match": StageResult(rows, rows, "rows", statistics.median(seconds)),
    }


@dataclass(frozen=True)
class _Window:
    """What is still needed of a window once its facts are stored."""

    close: WindowClosed
    answer_key: frozenset[ReconException]
    # The lines it should leave on the waiting list.
    waiting: frozenset[tuple[date, str]]
    # Capture and settlement entries that closing it should post.
    expected_entries: int
    stage: StageResult


def _record_window(
    facts: FactRecorder, seed: int, rows: int, window_id: str, first_ref: int
) -> _Window:
    """Record the facts of a new window."""
    data = generate(seed, rows, window_id, first_ref)
    total = len(data.captures) + len(data.rows)
    recorded = _Tally()
    record_fact = RecordFact(facts)
    with (
        _stage(f"record {window_id}", recorded, total) as timer,
        ThreadPoolExecutor(WORKERS) as pool,
    ):
        # In batches, so that little is left to cancel after a failure or Ctrl-C.
        for batch in batched(chain(data.captures, data.rows), 1000, strict=False):
            for _ in pool.map(record_fact, batch):
                recorded.add()
    return _Window(
        close=data.close,
        answer_key=data.answer_key,
        waiting=waiting_lines(data),
        expected_entries=count_expected_entries(data),
        stage=StageResult(rows, total, "facts", timer.seconds),
    )


class _Outbox(MessageSender):
    """Keeps the messages that are sent, in place of a queue."""

    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send(self, messages: Iterable[OutgoingMessage]) -> None:
        self.messages.extend(messages)


class _Times(NamedTuple):
    """The seconds of each step that a function on AWS does in one call."""

    # Closing the window, up to the messages for its parts.
    close: float
    parts: list[float]


def _close(stores: Stores, event: WindowClosed, facts_per_part: int | None) -> _Times:
    """Reconcile the window, and return what each step took, if it went in parts.

    A part that is already posted is not sent again, so a second close may post nothing.
    """
    facts, ledger, calendar = stores
    reconcile = ReconcilePayment(cards=ledger, rows=ledger, exceptions=ledger)
    flag = FlagPayment(cards=ledger)
    # No day starts in a run, so nothing is overdue.
    post_facts = PostFacts(reconcile, flag, calendar, workers=WORKERS)
    outbox = _Outbox()
    close_seconds = 0.0
    if facts_per_part is None:
        closed = CloseWindow(windows=facts, facts=facts, post_facts=post_facts)(event)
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
        # Decoded from the message, as the function that posts a part gets it.
        part = part_from_json(message.body)
        start = time.perf_counter()
        post_part(part)
        seconds.append(time.perf_counter() - start)
    return _Times(close_seconds, seconds)
