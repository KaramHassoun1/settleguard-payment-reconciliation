"""Runs the stages of a benchmark and times them. Those for late payments are in `late`."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime

from domain.models.events import WindowClosedEvent
from domain.models.fact import Fact
from domain.models.payment_match import ReconciliationException, match_window
from domain.models.window_part import require_facts_per_part
from domain.ports.fact_recorder_port import FactRecorderPort
from entrypoints.bench.checks import (
    check_ledger,
    count_double_posts,
    count_expected_entries,
    matches_answer_key,
    waiting_lines,
)
from entrypoints.bench.environment import environment
from entrypoints.bench.late import measure_late
from entrypoints.bench.report import BenchReport, StageResult
from entrypoints.bench.stages import WORKERS, ProgressCounter, close, record, stage
from entrypoints.bench.wiring import temporary_stores
from synthetic.generator import MIN_ROWS, generate

# Rows of the window that is closed again.
REPEAT_ROWS = 1_000
MATCH_RUNS = 3


def run(
    rows: int,
    post_rows: int,
    seed: int,
    facts_per_part: int | None = None,
    late_payments: int | None = None,
) -> BenchReport:
    """Generate and match `rows` rows, then record and post a data set of `post_rows` rows.

    With `facts_per_part`, the windows are closed in parts of about that many facts. With
    `late_payments`, that many payments are then settled late, and as many are flagged as overdue.
    """
    check_sizes(rows, post_rows, facts_per_part, late_payments)
    run_date = datetime.now(UTC).date().isoformat()
    start = time.perf_counter()
    repeat_rows = min(REPEAT_ROWS, post_rows)
    posted = ProgressCounter()
    with temporary_stores(posted.add) as stores:
        facts, ledger, _ = stores
        matching_ok, matching = _match_all(rows, seed)

        # Closed again first, while the table is small, so that counting the entries is quick.
        # A window uses at most 2 * rows references, so starting above the sample's shares none.
        repeat = _record_window(facts, seed, repeat_rows, "repeat", first_ref=1 + 2 * post_rows)
        with stage("close the repeat window again"):
            close(stores, repeat.close, facts_per_part)
            before = len(ledger.list_entries())
            posted.value = 0
            close(stores, repeat.close, facts_per_part)
            if facts_per_part is not None:
                # Parts recorded as posted are not sent again, so only a close in one go makes
                # the ledger refuse every entry a second time.
                close(stores, repeat.close, None)
            repeat_entries = len(ledger.list_entries())
            double_posts = count_double_posts(posted.value, before, repeat_entries)

        sample = _record_window(facts, seed, post_rows, "sample", first_ref=1)
        posted.value = 0
        with stage("post", posted) as timer:
            times = close(stores, sample.close, facts_per_part)
        post = StageResult(post_rows, posted.value, "entries", timer.seconds)

        with stage("check the ledger"):
            checked = check_ledger(
                ledger,
                answer_key=sample.answer_key | repeat.answer_key,
                waiting=sample.waiting | repeat.waiting,
                earlier_entries=repeat_entries,
                expected_entries=sample.expected_entries,
            )

    # After the tables of the sample are gone, because DynamoDB Local keeps a table in memory.
    late_stages: dict[str, StageResult] = {}
    late = None
    if late_payments is not None:
        late_stages, late = measure_late(late_payments, seed, facts_per_part)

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
        stages={**matching, "record": sample.stage, "post": post, **late_stages},
        answer_key_ok=matching_ok and checked.answer_key_ok,
        trial_balance_ok=checked.trial_balance_ok,
        double_posts=double_posts,
        expected_entries=sample.expected_entries,
        posted_entries=checked.posted_entries,
        all_entries_posted=checked.all_entries_posted,
        environment=environment(),
        late=late,
    )


def check_sizes(
    rows: int, post_rows: int, facts_per_part: int | None, late_payments: int | None = None
) -> None:
    if not MIN_ROWS <= post_rows <= rows:
        raise ValueError(f"post_rows must be between {MIN_ROWS} and rows ({rows}): {post_rows}")
    if facts_per_part is not None:
        require_facts_per_part(facts_per_part)
    if late_payments is not None and late_payments < MIN_ROWS:
        raise ValueError(f"late_payments must be at least {MIN_ROWS}: {late_payments}")


def _match_all(rows: int, seed: int) -> tuple[bool, dict[str, StageResult]]:
    """Whether matching agrees with the answer key, and the timings of both stages.

    A function of its own so that the data set is released before the next one is built.
    """
    with stage("generate") as generating:
        data = generate(seed, rows)

    seconds = []
    agrees = True
    with stage("match"):
        for _ in range(MATCH_RUNS):
            start = time.perf_counter()
            result = match_window(data.captures, data.rows)
            seconds.append(time.perf_counter() - start)
            agrees = agrees and matches_answer_key(result, data)

    return agrees, {
        "generate": StageResult(rows, rows, "rows", generating.seconds),
        "match": StageResult(rows, rows, "rows", statistics.median(seconds)),
    }


@dataclass(frozen=True)
class _Window:
    """What is still needed of a window once its facts are stored."""

    close: WindowClosedEvent
    answer_key: frozenset[ReconciliationException]
    # The lines it should leave on the waiting list.
    waiting: frozenset[tuple[date, str]]
    # Capture and settlement entries that closing it should post.
    expected_entries: int
    stage: StageResult


def _record_window(
    fact_recorder_port: FactRecorderPort, seed: int, rows: int, window_id: str, first_ref: int
) -> _Window:
    """Record the facts of a new window."""
    data = generate(seed, rows, window_id, first_ref)
    events: list[Fact] = [*data.captures, *data.rows]
    seconds = record(fact_recorder_port, window_id, events)
    return _Window(
        close=data.close,
        answer_key=data.answer_key,
        waiting=waiting_lines(data),
        expected_entries=count_expected_entries(data),
        stage=StageResult(rows, len(events), "facts", seconds),
    )
