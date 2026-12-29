"""Benchmark the local core and check what it wrote.

    python -m entrypoints.bench [--rows N] [--post-rows N] [--seed N]
        [--facts-per-part N] [--json PATH]

Matching runs on every row. Recording facts and closing the window run against DynamoDB Local on
`--post-rows` rows. With `--facts-per-part`, a window is closed in parts that are posted one after
another, and the times of the close and of the slowest part are reported. The exit status is 1 if
any check fails.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from itertools import batched, chain
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import uuid4

from adapters.dynamodb.client import create_table, make_client
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from application.codec import part_from_json
from application.parts import require_facts_per_part
from application.ports import FactRecorder, MessageSender, OutgoingMessage
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.close_window import CloseWindow
from application.use_cases.post_part import PostPart
from application.use_cases.record_fact import RecordFact
from domain.events import WindowClosed
from domain.matching import ReconException, match
from entrypoints.reports import balances_to_zero, verdict
from synthetic.generator import MIN_ROWS, generate

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

DEFAULT_ROWS = 200_000
DEFAULT_POST_ROWS = 20_000
# Rows of the window that is closed again.
REPEAT_ROWS = 1_000
# Threads that write facts, and threads that post. Each of those writes is a transaction.
WORKERS = 8
MATCH_RUNS = 3
PROGRESS_SECONDS = 10
# The time limits of the functions that close a window and that post a part. A test compares them
# with the stack.
RECORD_EVENTS_TIMEOUT_SECONDS = 60
POST_PARTS_TIMEOUT_SECONDS = 300
ENDPOINT_PORT = 18000
DISCLAIMER = "Local results. Not a measure of AWS throughput."


@dataclass(frozen=True)
class StageResult:
    # Settlement rows in the data set the stage ran on.
    rows: int
    # What the stage handled, in `unit`. The rate is this per second.
    count: int
    unit: str
    seconds: float
    rate: float = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", self.count / self.seconds)


@dataclass(frozen=True)
class Environment:
    python: str
    machine: str
    cpu_count: int | None
    dynamodb_local: str


@dataclass(frozen=True)
class BenchReport:
    rows: int
    post_rows: int
    seed: int
    workers: int
    # None if each window was closed in one go, and then the next three are 0.
    facts_per_part: int | None
    # Of the sample window: the wall time of `CloseInParts`, with nothing sent to SQS, how many
    # parts it gave, and the wall time of the slowest one.
    close_in_parts_seconds: float
    parts: int
    slowest_part_seconds: float
    # Rows of the window that is closed again, and how often matching is timed.
    repeat_rows: int
    match_runs: int
    # The day the run started, in UTC.
    run_date: str
    # From the start of `run` to the end of the checks.
    total_seconds: float
    stages: dict[str, StageResult]
    answer_key_ok: bool
    trial_balance_ok: bool
    # From closing the repeat window again: the entries this wrote, or the entries it added to
    # the ledger, whichever is more. An overwrite adds nothing, and a copy may bypass the hook.
    double_posts: int
    # Entries the matcher's result calls for on the sample, and entries the ledger holds for it.
    expected_entries: int
    posted_entries: int
    all_entries_posted: bool
    environment: Environment

    @property
    def passed(self) -> bool:
        checks = (self.answer_key_ok, self.trial_balance_ok, self.all_entries_posted)
        return all(checks) and self.double_posts == 0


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


@contextmanager
def _temporary_table(client: DynamoDBClient) -> Iterator[str]:
    name = f"bench-{uuid4().hex}"
    create_table(client, name)
    try:
        yield name
    finally:
        client.delete_table(TableName=name)


def run(rows: int, post_rows: int, seed: int, facts_per_part: int | None = None) -> BenchReport:
    """Generate and match `rows` rows, then record and post a data set of `post_rows` rows.

    With `facts_per_part`, the windows are closed in parts of about that many facts.
    """
    _check_sizes(rows, post_rows, facts_per_part)
    run_date = datetime.now(UTC).date().isoformat()
    start = time.perf_counter()
    repeat_rows = min(REPEAT_ROWS, post_rows)
    client = make_client()
    with _temporary_table(client) as table:
        matching_ok, matching = _match_all(rows, seed)
        facts = DynamoFactStore(client, table)
        posted = _Tally()
        # The hook runs once for each entry that is newly written.
        ledger = DynamoLedger(client, table, partial(_count_posted, posted))

        # Closed again first, while the table is small, so that counting the entries is quick.
        # A window uses at most 2 * rows references, so starting above the sample's shares none.
        repeat = _record_window(facts, seed, repeat_rows, "repeat", first_ref=1 + 2 * post_rows)
        with _stage("close the repeat window again"):
            _close(facts, ledger, repeat.close, facts_per_part)
            before = len(ledger.entries())
            posted.value = 0
            _close(facts, ledger, repeat.close, facts_per_part)
            if facts_per_part is not None:
                # Parts recorded as posted are not sent again, so only a close in one go makes
                # the ledger refuse every entry a second time.
                _close(facts, ledger, repeat.close, None)
            repeat_entries = len(ledger.entries())
            double_posts = max(posted.value, repeat_entries - before)

        sample = _record_window(facts, seed, post_rows, "sample", first_ref=1)
        posted.value = 0
        with _stage("post", posted) as timer:
            times = _close(facts, ledger, sample.close, facts_per_part)
        post = StageResult(post_rows, posted.value, "entries", timer.seconds)

        with _stage("check the ledger"):
            stored_ok = set(ledger.exceptions()) == sample.answer_key | repeat.answer_key
            entries = ledger.entries()
            balanced = balances_to_zero(entries)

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
        answer_key_ok=matching_ok and stored_ok,
        trial_balance_ok=balanced,
        double_posts=double_posts,
        expected_entries=sample.expected_entries,
        posted_entries=len(entries) - repeat_entries,
        all_entries_posted=len(entries) - repeat_entries == sample.expected_entries,
        environment=_environment(),
    )


def _check_sizes(rows: int, post_rows: int, facts_per_part: int | None) -> None:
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
            agrees = agrees and set(result.exceptions) == data.answer_key

    return agrees, {
        "generate": StageResult(rows, rows, "rows", generating.seconds),
        "match": StageResult(rows, rows, "rows", statistics.median(seconds)),
    }


@dataclass(frozen=True)
class _Window:
    """What is still needed of a window once its facts are stored."""

    close: WindowClosed
    answer_key: frozenset[ReconException]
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
    # Matched here, from the generated data, so that the expectation does not come from the store.
    result = match(data.captures, data.rows)
    return _Window(
        close=data.close,
        answer_key=data.answer_key,
        expected_entries=len(result.postable_captures) + len(result.matches),
        stage=StageResult(rows, total, "facts", timer.seconds),
    )


def _count_posted(posted: _Tally, point: str) -> None:
    if point == "after_post":
        posted.add()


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


def _close(
    facts: DynamoFactStore, ledger: DynamoLedger, event: WindowClosed, facts_per_part: int | None
) -> _Times:
    """Reconcile the window, and return what each step took, if it went in parts.

    A part that is already posted is not sent again, so a second close may post nothing.
    """
    outbox = _Outbox()
    close_seconds = 0.0
    if facts_per_part is None:
        closed = CloseWindow(facts, facts, ledger, ledger, WORKERS)(event)
    else:
        close_in_parts = CloseInParts(facts, facts, outbox, facts_per_part)
        start = time.perf_counter()
        closed = close_in_parts(event)
        close_seconds = time.perf_counter() - start
    if not closed:
        raise RuntimeError(f"window {event.window_id} is missing facts that were recorded")
    post_part = PostPart(facts, facts, facts, ledger, ledger, WORKERS)
    seconds = []
    for message in outbox.messages:
        # Decoded from the message, as the function that posts a part gets it.
        part = part_from_json(message.body)
        start = time.perf_counter()
        post_part(part)
        seconds.append(time.perf_counter() - start)
    return _Times(close_seconds, seconds)


def _environment() -> Environment:
    cpu = _output("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()
    # The server does not report its version, so ask Docker which image holds the port.
    image = _output("docker", "ps", "--filter", f"publish={ENDPOINT_PORT}", "--format={{.Image}}")
    return Environment(
        python=platform.python_version(),
        machine=f"{cpu}, {platform.system()} {platform.release()} {platform.machine()}",
        cpu_count=os.cpu_count(),
        dynamodb_local=image.rpartition(":")[2] or "unknown",
    )


def _output(*command: str) -> str:
    """What the command prints, or nothing if it cannot be run."""
    try:
        done = subprocess.run(  # noqa: S603 - the callers pass fixed commands
            command, capture_output=True, text=True, timeout=10, check=True
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def _render(report: BenchReport) -> str:
    env = report.environment
    stages = [
        f"{name:<9}{stage.rows:>9,}{stage.count:>10,} {stage.unit:<8}"
        f"{stage.seconds:>9.2f}{stage.rate:>12,.0f}/s"
        for name, stage in report.stages.items()
    ]
    parts = []
    if report.parts:
        parts += [
            f"close           {report.close_in_parts_seconds:.1f} s "
            f"of the {RECORD_EVENTS_TIMEOUT_SECONDS} s a function has, "
            "without sending the parts to SQS",
            f"parts           {report.parts}, the slowest took {report.slowest_part_seconds:.1f} s "
            f"of the {POST_PARTS_TIMEOUT_SECONDS} s a function has",
        ]
    return "\n".join(
        [
            f"Matching ran on {report.rows:,} rows, median of {report.match_runs} runs. "
            f"Recording and posting ran on {report.post_rows:,} rows with {report.workers} "
            f"threads. Seed {report.seed}.",
            "",
            f"{'stage':<9}{'rows':>9}{'handled':>10} {'':<8}{'seconds':>9}{'rate':>14}",
            *stages,
            "",
            f"answer key      {verdict(report.answer_key_ok)}",
            f"trial balance   {verdict(report.trial_balance_ok)}",
            f"entries posted  {verdict(report.all_entries_posted)} "
            f"({report.posted_entries:,} of {report.expected_entries:,} expected)",
            f"double posts    {report.double_posts} "
            f"(entries written or added by closing a {report.repeat_rows:,}-row window again)",
            *parts,
            "",
            f"Machine: {env.machine}, {env.cpu_count} CPUs",
            f"Python {env.python}, DynamoDB Local {env.dynamodb_local}",
            f"Run on {report.run_date} (UTC), {report.total_seconds:.0f} seconds in all",
            DISCLAIMER,
        ]
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m entrypoints.bench")
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS, help="rows to match")
    parser.add_argument(
        "--post-rows", type=int, default=DEFAULT_POST_ROWS, help="rows to record and post"
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--facts-per-part", type=int, help="close each window in parts of about this many facts"
    )
    parser.add_argument("--json", type=Path, help="also write the results to this file")
    args = parser.parse_args(argv)
    try:
        _check_sizes(args.rows, args.post_rows, args.facts_per_part)
    except ValueError as error:
        parser.error(str(error))

    report = run(args.rows, args.post_rows, args.seed, args.facts_per_part)
    print(_render(report))
    if args.json is not None:
        args.json.write_text(json.dumps(asdict(report), indent=2) + "\n")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
