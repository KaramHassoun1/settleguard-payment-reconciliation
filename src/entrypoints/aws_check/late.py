"""A second window, which pays some of the payments that the first one left waiting.

Paying one takes its line off the waiting list. A single window never does that, and only AWS can
show that the limited right to delete allows it.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

from domain.models.events import Event, SettlementRow, WindowClosedEvent
from domain.models.message_codec import event_to_json
from domain.models.window_part import split_window
from entrypoints.aws_check.report import LatePayoutResult, say
from entrypoints.aws_check.stack import Deployment
from entrypoints.aws_check.watching import (
    DeploymentSnapshot,
    RetryDeadline,
    look_at,
    wait_for_parts,
)
from synthetic.generator import Dataset, make_rows

LATE_PAYOUTS = 10
# A few rows take seconds. A refused right would otherwise hold the run for hours, because the queue
# shows a failed message again only after 30 minutes.
LATE_TIMEOUT = timedelta(minutes=10)


@dataclass(frozen=True)
class LatePayouts:
    """The window of late payouts: a correct row for each payment it pays, and its close event."""

    rows: tuple[SettlementRow, ...]
    close: WindowClosedEvent


def late_payouts(data: Dataset, seed: int) -> LatePayouts | None:
    """For the first payments that wait, dated like their window. None if none waits."""
    waiting = sorted(data.waiting, key=lambda capture: capture.payment_ref)[:LATE_PAYOUTS]
    if not waiting:
        return None
    window_id = f"{data.close.window_id}-late"
    rng = random.Random(seed)  # noqa: S311 - not a secret
    rows = tuple(
        row for capture in waiting for row in make_rows(rng, capture, window_id, scenario=None)
    )
    close = WindowClosedEvent(f"{window_id}-close", window_id, 0, len(rows), data.close.window_date)
    return LatePayouts(rows, close)


def send_late_payouts(
    deployment: Deployment,
    payouts: LatePayouts,
    run_deadline: datetime,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> LatePayoutResult:
    """Upload the window in one file, and wait until it is posted.

    Nothing is uploaded if the run has no time left, because nothing would be looked at.
    """
    window_id = payouts.close.window_id
    parts = set(split_window(payouts.close))
    started = now()
    left = run_deadline - started
    cut_short = left < LATE_TIMEOUT
    if left <= timedelta():
        say(f"no time is left for late payouts, so window {window_id} is not uploaded")
        return LatePayoutResult(
            window_id=window_id,
            rows=len(payouts.rows),
            sent=False,
            posted=False,
            cut_short=cut_short,
            dead_lettered=False,
            seconds=0,
        )
    timeout = min(LATE_TIMEOUT, left)
    patience = RetryDeadline(window_id, started + timeout, now, sleep)

    def put() -> None:
        # The lines are made anew for every attempt, because an attempt uses them up.
        events: tuple[Event, ...] = (*payouts.rows, payouts.close)
        lines = map(event_to_json, events)
        deployment.put(f"inbox/{window_id}.jsonl", lines)

    say(f"uploading {len(payouts.rows)} late payouts as window {window_id}")
    patience.ask(put, f"with the file of window {window_id} perhaps not uploaded")
    look = partial(look_at, deployment, window_id, parts, now)
    wait = wait_for_parts(
        look, DeploymentSnapshot(started, {}, 0), len(parts), started, timeout, patience
    )
    return LatePayoutResult(
        window_id=window_id,
        rows=len(payouts.rows),
        sent=True,
        posted=wait.last.posted == len(parts),
        cut_short=cut_short,
        dead_lettered=bool(wait.last.dead_letters),
        seconds=wait.waited.total_seconds(),
    )
