"""Sends a window through the stack, waits until it is posted, and reads what that cost."""

from __future__ import annotations

import random
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple

from botocore.exceptions import BotoCoreError, ClientError

from application.codec import to_json
from application.parts import split
from entrypoints.aws_check.checks import check_ledger
from entrypoints.aws_check.report import (
    CheckReport,
    LedgerResult,
    Writes,
    describe,
    one_line,
    say,
)
from entrypoints.aws_check.stack import METRICS, CannotRun, Deployment, is_temporary
from entrypoints.reports import verdict
from synthetic.generator import Dataset, generate

FILES = 4
# One event in this many is uploaded a second time.
REPEAT_ONE_IN = 20
POLL_SECONDS = 2
# CloudWatch shows what happened a few minutes late.
METRICS_DELAY_SECONDS = 180

# From the cost table of the design. An estimate, which leaves conflicts out.
WRITE_UNITS_PER_FACT = 4
WRITE_UNITS_PER_ENTRY = 4
# The price of an on-demand write unit by Region, from the AWS price list of December 2026.
NANODOLLARS_PER_WRITE_UNIT = {"us-east-1": 625, "eu-north-1": 670}
# Its price stands in for that of a Region not listed above. The report names the one it used.
DEFAULT_PRICE_REGION = "us-east-1"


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
                        f"AWS was out of reach until the timeout, {outcome}: {one_line(error)}"
                    ) from error
                if not said:
                    say(f"no answer from AWS yet, trying again: {one_line(error)}")
                    said = True
            self.sleep(POLL_SECONDS)


class Window(NamedTuple):
    """A generated window, and what it was generated from besides its size and its ID."""

    data: Dataset
    seed: int
    first_ref: int


class _Look(NamedTuple):
    """What one look at the stack saw."""

    began: datetime
    dead_letters: dict[str, int]
    # How many parts of the window are posted.
    posted: int


class _Wait(NamedTuple):
    """How the wait for the parts ended."""

    last: _Look
    # From the start of the check until the last look ended, and until the look before it began.
    waited: timedelta
    waited_before: timedelta


def new_window(rows: int, seed: int, now: datetime) -> Window:
    """A window with an ID of its own, and payments that hardly any other run can have used."""
    # Out of ten billion references, of which a window uses fewer than 2 * rows.
    first_ref = secrets.randbelow(10**10 - 2 * rows)
    # Dated with the day of the run, so that no day message finds its payments overdue already.
    today = now.astimezone(UTC).date()
    data = generate(seed, rows, f"check-{now:%Y%m%dT%H%M%S.%fZ}", first_ref, today)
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

    def look() -> _Look:
        began = now()
        posted = parts & deployment.facts.posted_parts(window_id)
        return _Look(began, deployment.dead_letters(), len(posted))

    uploaded = 0
    started = now()
    # Asked while nothing is uploaded, because a refusal costs nothing yet.
    deployment.metrics(started - timedelta(minutes=1), started)
    first = look()
    patience = _Patience(window_id, started + timeout, now, sleep)
    if not first.dead_letters:
        source = describe(window_id, len(data.rows), window.seed, window.first_ref)
        say(f"uploading window {source}")
        uploaded = _upload(deployment, window, patience)

    wait = _wait_for_parts(look, first, len(parts), started, timeout, patience)
    dead_letters, posted = wait.last.dead_letters, wait.last.posted
    ledger = writes = None
    if posted == len(parts) and not dead_letters:
        dead_letters, ledger, writes = _inspect(deployment, data, started, patience)
    return CheckReport(
        window_id=window_id,
        rows=len(data.rows),
        seed=window.seed,
        first_ref=window.first_ref,
        uploaded_events=uploaded,
        parts=len(parts),
        posted_parts=posted,
        seconds=wait.waited.total_seconds(),
        seconds_at_least=wait.waited_before.total_seconds(),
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


def _wait_for_parts(
    look: Callable[[], _Look],
    first: _Look,
    parts: int,
    started: datetime,
    timeout: timedelta,
    patience: _Patience,
) -> _Wait:
    """Look until every part is posted, a dead letter shows or the time is up."""
    last = first
    waited = waited_before = timedelta()
    said = None
    while not last.dead_letters and last.posted < parts and waited < timeout:
        waited_before = last.began - started
        patience.sleep(POLL_SECONDS)
        last = patience.ask(look)
        waited = patience.now() - started
        # A line for every change, and one a minute.
        progress = last.posted, waited // timedelta(minutes=1)
        if progress != said:
            seconds = waited.total_seconds()
            say(f"{last.posted} of {parts} parts posted after {seconds:.0f} s")
            said = progress
    return _Wait(last, waited, waited_before)


def _inspect(
    deployment: Deployment, data: Dataset, started: datetime, patience: _Patience
) -> tuple[dict[str, int], LedgerResult, Writes]:
    """What the run left: the dead letters, the ledger of the window and the writes."""
    say(f"waiting {METRICS_DELAY_SECONDS} s for the metrics")
    patience.sleep(METRICS_DELAY_SECONDS)
    patience.deadline += timedelta(seconds=METRICS_DELAY_SECONDS)
    # Only now, so that a message that arrived late cannot go unnoticed.
    dead_letters = patience.ask(deployment.dead_letters)
    ledger = patience.ask(lambda: check_ledger(deployment.ledger, data))
    # Before the metrics, because asking for them can take until the deadline.
    say(
        f"ledger {verdict(ledger.digest_ok)}, "
        f"trial balance {verdict(ledger.trial_balance_ok)}, "
        f"waiting list {verdict(ledger.waiting_ok)}, "
        f"dead letters {verdict(not dead_letters)}"
    )
    metrics: Mapping[str, float] = {}
    problem = None
    try:
        metrics = patience.ask(
            lambda: deployment.metrics(started, patience.now()),
            at_deadline="so the writes of this run are not known",
        )
    except (BotoCoreError, ClientError, CannotRun) as error:
        # The result for the ledger stands without them.
        problem = one_line(error)
    writes = _writes(metrics, problem, data, ledger.expected_entries, deployment.region)
    return dead_letters, ledger, writes


def _writes(
    metrics: Mapping[str, float],
    problem: str | None,
    data: Dataset,
    expected_entries: int,
    region: str,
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
    price_region = region if region in NANODOLLARS_PER_WRITE_UNIT else DEFAULT_PRICE_REGION
    return Writes(
        problem=problem,
        conflicts=_count(metrics, "conflicts"),
        throttled=_count(metrics, "throttled"),
        units=units,
        cost_microdollars=None if units is None else _microdollars(units, price_region),
        estimated_units=estimate,
        estimated_cost_microdollars=_microdollars(estimate, price_region),
        price_region=price_region,
    )


def _count(metrics: Mapping[str, float], id: str) -> int | None:
    return round(metrics[id]) if id in metrics else None


def _microdollars(write_units: int, price_region: str) -> int:
    return write_units * NANODOLLARS_PER_WRITE_UNIT[price_region] // 1000
