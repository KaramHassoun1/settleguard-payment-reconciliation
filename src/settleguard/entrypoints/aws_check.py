"""Check a deployed stack with a generated window, or list what is left after deleting one.

    python -m settleguard.entrypoints.aws_check run [--rows N] [--seed N] [--stack NAME]
        [--timeout-minutes N] [--json PATH]
    python -m settleguard.entrypoints.aws_check leftovers [--stack NAME]

This calls AWS, with the credentials and the Region of the environment. `run` uploads files to the
stack, waits until every part of the window is posted, and compares the ledger with the expected
one. `leftovers` only reads. The exit status is 0 if the check passed or nothing is left, 1 if it
failed or something is left, and 2 if it could not run or could not see how the run ended.

Use one `run` at a time on a stack, because the write units are counted for the whole table.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

from botocore.exceptions import BotoCoreError, ClientError

from settleguard.application.codec import to_json
from settleguard.application.parts import split
from settleguard.application.ports import Fact, Ledger
from settleguard.domain.digest import ledger_digest
from settleguard.domain.journal import STATUS_CHANGES, Entry, capture_entry, settlement_entry
from settleguard.domain.matching import ReconException, match
from settleguard.entrypoints.deployed_stack import (
    METRICS,
    CannotRun,
    Deployment,
    Leftovers,
    connect,
    find_leftovers,
    is_temporary,
)
from settleguard.entrypoints.reports import balances_to_zero, verdict
from settleguard.synthetic.generator import MIN_ROWS, Dataset, generate

DEFAULT_ROWS = 1_000
DEFAULT_STACK = "SettleGuard"
# A close event waits up to 15 minutes between two looks, and a part that failed for 30, so a large
# window takes long even if all is well.
DEFAULT_TIMEOUT_MINUTES = 180
FILES = 4
# One event in this many is uploaded a second time.
REPEAT_ONE_IN = 20
POLL_SECONDS = 2
# CloudWatch shows what happened a few minutes late.
METRICS_DELAY_SECONDS = 180

# From the cost table of the design. An estimate, which leaves conflicts out.
WRITE_UNITS_PER_FACT = 4
WRITE_UNITS_PER_ENTRY = 4
# $0.625 per million, the price of on-demand write units in us-east-1.
NANODOLLARS_PER_WRITE_UNIT = 625


@dataclass(frozen=True)
class LedgerResult:
    """The window in the ledger, next to what the matcher gives for the generated data."""

    expected_digest: str
    digest: str
    expected_entries: int
    entries: int
    expected_exceptions: int
    exceptions: int
    trial_balance_ok: bool

    @property
    def digest_ok(self) -> bool:
        return self.digest == self.expected_digest


@dataclass(frozen=True)
class Writes:
    """What CloudWatch counted for the table during the run, next to the estimate."""

    # Why any of the next four is None, which means that it is not known.
    problem: str | None
    # Items refused because another transaction held them. One transaction can count twice.
    conflicts: int | None
    throttled: int | None
    units: int | None
    cost_microdollars: int | None
    estimated_units: int
    estimated_cost_microdollars: int


@dataclass(frozen=True)
class CheckReport:
    # With the next three, all that it takes to generate the window again.
    window_id: str
    rows: int
    seed: int
    first_ref: int
    # Repeats included. 0 if a dead-letter queue was not empty before the run.
    uploaded_events: int
    parts: int
    posted_parts: int
    # From the start of the check, shortly before the first upload, until the last part was seen as
    # posted, or until the wait was given up.
    seconds: float
    # The same until the look before that began. The last part was posted between the two.
    seconds_at_least: float
    # By the name of the queue.
    dead_letters: dict[str, int]
    # Both None if the wait was given up.
    ledger: LedgerResult | None
    writes: Writes | None

    @property
    def ledger_ok(self) -> bool:
        return self.ledger is not None and self.ledger.digest_ok

    @property
    def passed(self) -> bool:
        balanced = self.ledger is not None and self.ledger.trial_balance_ok
        return (
            self.posted_parts == self.parts
            and not self.dead_letters
            and self.ledger_ok
            and balanced
        )


@dataclass
class _Patience:
    """Calls AWS again while it is out of reach, up to a deadline."""

    window_id: str
    deadline: datetime
    now: Callable[[], datetime]
    sleep: Callable[[float], None]

    def ask[T](self, call: Callable[[], T], at_deadline: str = "") -> T:
        """What `call` returns. Raises CannotRun at the deadline, and a refusal at once.

        `at_deadline` is what to say then, if it is not that the end of the window is unknown.
        """
        said = False
        while True:
            try:
                return call()
            except (BotoCoreError, ClientError) as error:
                if not is_temporary(error):
                    raise
                if self.now() >= self.deadline:
                    outcome = at_deadline or f"so it is not known how window {self.window_id} ended"
                    raise CannotRun(
                        f"AWS was out of reach until the timeout, {outcome}: {_one_line(error)}"
                    ) from error
                if not said:
                    _say(f"no answer from AWS yet, trying again: {_one_line(error)}")
                    said = True
            self.sleep(POLL_SECONDS)


class _Contents(NamedTuple):
    """What a ledger holds of one window."""

    entries: Sequence[Entry]
    statuses: Mapping[str, str]
    exceptions: Sequence[ReconException]


class Window(NamedTuple):
    """A generated window, and what it was generated from besides its size and its ID."""

    data: Dataset
    seed: int
    first_ref: int


def new_window(rows: int, seed: int, now: datetime) -> Window:
    """A window with an ID of its own, and payments that hardly any other run can have used."""
    # Out of ten billion references, of which a window uses fewer than 2 * rows.
    first_ref = secrets.randbelow(10**10 - 2 * rows)
    data = generate(seed, rows, f"check-{now:%Y%m%dT%H%M%S.%fZ}", first_ref)
    return Window(data, seed, first_ref)


def check(
    deployment: Deployment,
    window: Window,
    timeout: timedelta,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> CheckReport:
    """Upload the window, wait until it is posted, and compare the ledger with the expected one."""
    data = window.data
    window_id = data.close.window_id
    parts = set(split(data.close))

    def look() -> tuple[datetime, dict[str, int], int]:
        """When this look began, the dead letters, and how many parts are posted."""
        began = now()
        posted = parts & deployment.facts.posted_parts(window_id)
        return began, deployment.dead_letters(), len(posted)

    uploaded = 0
    started = now()
    # Asked while nothing is uploaded, because a refusal costs nothing yet.
    deployment.metrics(started - timedelta(minutes=1), started)
    began, dead_letters, posted = look()
    patience = _Patience(window_id, started + timeout, now, sleep)
    if not dead_letters:
        source = _describe(window_id, len(data.rows), window.seed, window.first_ref)
        _say(f"uploading window {source}")
        uploaded = _upload(deployment, window, patience)

    waited = waited_before = timedelta()
    said = None
    while not dead_letters and posted < len(parts) and waited < timeout:
        waited_before = began - started
        sleep(POLL_SECONDS)
        began, dead_letters, posted = patience.ask(look)
        waited = now() - started
        # A line for every change, and one a minute.
        progress = posted, waited // timedelta(minutes=1)
        if progress != said:
            seconds = waited.total_seconds()
            _say(f"{posted} of {len(parts)} parts posted after {seconds:.0f} s")
            said = progress

    ledger = writes = None
    if posted == len(parts) and not dead_letters:
        _say(f"waiting {METRICS_DELAY_SECONDS} s for the metrics")
        sleep(METRICS_DELAY_SECONDS)
        patience.deadline += timedelta(seconds=METRICS_DELAY_SECONDS)
        # Only now, so that a message that arrived late cannot go unnoticed.
        dead_letters = patience.ask(deployment.dead_letters)
        ledger = patience.ask(lambda: _check_ledger(deployment.ledger, data))
        # Before the metrics, because asking for them can take until the deadline.
        _say(
            f"ledger {verdict(ledger.digest_ok)}, "
            f"trial balance {verdict(ledger.trial_balance_ok)}, "
            f"dead letters {verdict(not dead_letters)}"
        )
        metrics: Mapping[str, float] = {}
        problem = None
        try:
            metrics = patience.ask(
                lambda: deployment.metrics(started, now()),
                at_deadline="so the writes of this run are not known",
            )
        except (BotoCoreError, ClientError, CannotRun) as error:
            # The result for the ledger stands without them.
            problem = _one_line(error)
        writes = _writes(metrics, problem, data, ledger.expected_entries)
    return CheckReport(
        window_id=window_id,
        rows=len(data.rows),
        seed=window.seed,
        first_ref=window.first_ref,
        uploaded_events=uploaded,
        parts=len(parts),
        posted_parts=posted,
        seconds=waited.total_seconds(),
        seconds_at_least=waited_before.total_seconds(),
        dead_letters=dead_letters,
        ledger=ledger,
        writes=writes,
    )


def _upload(deployment: Deployment, window: Window, patience: _Patience) -> int:
    """Upload the events with some repeats, shuffled over a few files, and return how many."""
    window_id = window.data.close.window_id
    # The seed has to give the same order again.
    rng = random.Random(window.seed)  # noqa: S311 - not a secret
    events = window.data.events()
    events += rng.choices(events, k=len(events) // REPEAT_ONE_IN)
    rng.shuffle(events)

    def put(number: int) -> None:
        # The lines are made anew for every attempt, because an attempt uses them up. A file that
        # arrives twice only repeats its events.
        lines = map(to_json, events[number::FILES])
        deployment.put(f"inbox/{window_id}-{number + 1}.jsonl", lines)

    for number in range(FILES):
        # At least, because the answer to an upload can be lost.
        at_deadline = f"with at least {number} of {FILES} files of window {window_id} uploaded"
        patience.ask(partial(put, number), at_deadline)
    return len(events)


def _check_ledger(ledger: Ledger, data: Dataset) -> LedgerResult:
    expected, stored = _expected(data), _stored(ledger, data)
    return LedgerResult(
        expected_digest=ledger_digest(*expected),
        digest=ledger_digest(*stored),
        expected_entries=len(expected.entries),
        entries=len(stored.entries),
        expected_exceptions=len(expected.exceptions),
        exceptions=len(stored.exceptions),
        trial_balance_ok=balances_to_zero(stored.entries),
    )


def _expected(data: Dataset) -> _Contents:
    """From the generated data alone, so that the expectation does not come from the store."""
    result = match(data.captures, data.rows)
    entries = [
        *map(capture_entry, result.postable_captures),
        *map(settlement_entry, result.matches),
    ]
    # Settlements come last, so a payment ends with the status that its last entry leaves.
    statuses = {entry.payment_ref: STATUS_CHANGES[entry.kind][1] for entry in entries}
    return _Contents(entries, statuses, result.exceptions)


def _stored(ledger: Ledger, data: Dataset) -> _Contents:
    """Everything that belongs to the window, whether or not it should be there.

    An entry does not name its window. It is found by its payment or by an event behind it, also
    those that should have no entry.
    """
    facts: list[Fact] = [*data.captures, *data.rows]
    refs = {fact.payment_ref for fact in facts}
    event_ids = {fact.event_id for fact in facts}
    return _Contents(
        [
            entry
            for entry in ledger.entries()
            if entry.payment_ref in refs or not event_ids.isdisjoint(entry.evidence_ids)
        ],
        {ref: status for ref, status in ledger.payment_statuses().items() if ref in refs},
        [e for e in ledger.exceptions() if e.window_id == data.close.window_id],
    )


def _writes(
    metrics: Mapping[str, float], problem: str | None, data: Dataset, expected_entries: int
) -> Writes:
    incomplete = [name for id, name in METRICS.items() if id not in metrics]
    if incomplete and problem is None:
        problem = f"CloudWatch gave no complete answer for {', '.join(incomplete)}"
    units = _count(metrics, "write_units")
    if not units:
        # No run does without writes, so the other counts have not arrived either.
        problem = problem or "CloudWatch does not show the writes of this run yet"
        metrics, units = {}, None
    facts = len(data.captures) + len(data.rows)
    estimate = WRITE_UNITS_PER_FACT * facts + WRITE_UNITS_PER_ENTRY * expected_entries
    return Writes(
        problem=problem,
        conflicts=_count(metrics, "conflicts"),
        throttled=_count(metrics, "throttled"),
        units=units,
        cost_microdollars=None if units is None else _microdollars(units),
        estimated_units=estimate,
        estimated_cost_microdollars=_microdollars(estimate),
    )


def _count(metrics: Mapping[str, float], id: str) -> int | None:
    return round(metrics[id]) if id in metrics else None


def _microdollars(write_units: int) -> int:
    return write_units * NANODOLLARS_PER_WRITE_UNIT // 1000


def _describe(window_id: str, rows: int, seed: int, first_ref: int) -> str:
    """All that it takes to generate a window again."""
    return f"{window_id}: {rows:,} rows, seed {seed}, first reference {first_ref}"


def _render(report: CheckReport) -> str:
    window = _describe(report.window_id, report.rows, report.seed, report.first_ref)
    if report.uploaded_events:
        source = f"{report.uploaded_events:,} events uploaded in {FILES} files, repeats included."
    else:
        source = "Nothing was uploaded, because a dead-letter queue was not empty."
    parts_ok = report.posted_parts == report.parts
    seconds = f"{report.seconds:.0f}"
    if parts_ok:
        seconds = f"{report.seconds_at_least:.0f} to {seconds}"
    queues = ", ".join(f"{count:,} in {name}" for name, count in report.dead_letters.items())
    lines = [
        f"Window {window}. {source}",
        "",
        f"parts posted    {verdict(parts_ok)} "
        f"({report.posted_parts} of {report.parts} after {seconds} s)",
        f"dead letters    {verdict(not report.dead_letters)} ({queues or 'none'})",
    ]
    if report.ledger is not None:
        ledger = report.ledger
        lines += [
            f"ledger          {verdict(report.ledger_ok)} "
            f"({ledger.entries:,} entries of {ledger.expected_entries:,} expected, "
            f"{ledger.exceptions:,} exceptions of {ledger.expected_exceptions:,})",
            f"digest          {ledger.digest}",
            f"expected        {ledger.expected_digest}",
            f"trial balance   {verdict(ledger.trial_balance_ok)}",
        ]
    if report.writes is not None:
        lines += ["", *_render_writes(report.writes)]
    return "\n".join([*lines, "", f"Result: {'passed' if report.passed else 'FAILED'}"])


def _render_writes(writes: Writes) -> list[str]:
    units = _or_not_reported(writes.units)
    if writes.cost_microdollars is not None:
        cost = _dollars(writes.cost_microdollars)
        units += f", or {cost} for writes alone at the price of us-east-1"
    return [
        "From CloudWatch, for the whole table during the run:",
        f"conflicts       {_or_not_reported(writes.conflicts)}",
        f"throttled       {_or_not_reported(writes.throttled)}",
        f"write units     {units}",
        *([f"reason          {writes.problem}"] if writes.problem else []),
        "",
        f"Estimate, not measured: {writes.estimated_units:,} write units, or "
        f"{_dollars(writes.estimated_cost_microdollars)} at the same price. "
        "The figures of the design, without conflicts.",
    ]


def _or_not_reported(count: int | None) -> str:
    return "not reported" if count is None else f"{count:,}"


def _render_leftovers(stack: str, found: Leftovers) -> str:
    if not found:
        return f"Nothing is left of {stack} in {found.region}."
    lines = [f"stack           {stack} ({found.stack_status})"] if found.stack_status else []
    lines += [f"tagged          {arn}" for arn in found.tagged]
    lines += [f"log group       {name}" for name in found.log_groups]
    if found.tagged:
        lines.append(
            "The tags of deleted resources can linger for a while. If in doubt, look again later."
        )
    return "\n".join(lines)


def _dollars(microdollars: int) -> str:
    """With enough digits to tell small amounts apart."""
    digits = 2 if microdollars >= 1_000_000 else 4
    return f"${microdollars / 1_000_000:,.{digits}f}"


def _one_line(error: Exception) -> str:
    """Some messages from AWS have several lines."""
    return " ".join(str(error).split())


def _say(progress: str) -> None:
    print(progress, file=sys.stderr, flush=True)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m settleguard.entrypoints.aws_check")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="post a generated window and check the ledger")
    run.add_argument("--rows", type=int, default=DEFAULT_ROWS, help="settlement rows to upload")
    run.add_argument("--seed", type=int, default=1)
    run.add_argument(
        "--timeout-minutes",
        type=int,
        default=DEFAULT_TIMEOUT_MINUTES,
        help="give up if the window is not posted by then",
    )
    run.add_argument("--json", type=Path, help="also write the results to this file")
    left = commands.add_parser("leftovers", help="list what is left of a deleted stack")
    for command in (run, left):
        command.add_argument("--stack", default=DEFAULT_STACK, help="the name of the stack")
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.rows < MIN_ROWS:
            run.error(f"--rows must be at least {MIN_ROWS}: {args.rows}")
        if args.timeout_minutes < 1:
            run.error(f"--timeout-minutes must be at least 1: {args.timeout_minutes}")
        if args.json is not None:
            try:
                _require_writable(args.json)
            except OSError as error:
                run.error(f"--json cannot be written: {error}")
    return args


def _require_writable(path: Path) -> None:
    """Raises OSError if the file cannot be written, and leaves everything as it was."""
    is_new = not path.exists()
    with path.open("a"):
        pass
    if is_new:
        path.unlink()


def main(
    argv: Sequence[str] | None = None,
    *,
    now: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parse(argv)
    try:
        if args.command == "leftovers":
            found = find_leftovers(args.stack)
            print(_render_leftovers(args.stack, found))
            return 1 if found else 0
        deployment = connect(args.stack)
        window = new_window(args.rows, args.seed, now())
        timeout = timedelta(minutes=args.timeout_minutes)
        report = check(deployment, window, timeout, now, sleep)
    except (BotoCoreError, ClientError, CannotRun) as error:
        _say(f"aws_check: {_one_line(error)}")
        return 2
    print(_render(report))
    if args.json is not None:
        results = {**asdict(report), "passed": report.passed}
        args.json.write_text(json.dumps(results, indent=2) + "\n")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
