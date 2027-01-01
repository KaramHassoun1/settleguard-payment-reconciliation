"""Waits for a stack while AWS is out of reach, and until a window is posted."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from botocore.exceptions import BotoCoreError, ClientError

from application.parts import Part
from entrypoints.aws_check.report import one_line, say
from entrypoints.aws_check.stack import CannotRun, Deployment, is_temporary

POLL_SECONDS = 2


@dataclass
class Patience:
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


class Look(NamedTuple):
    """What one look at the stack saw."""

    began: datetime
    dead_letters: dict[str, int]
    # How many parts of the window are posted.
    posted: int


class Wait(NamedTuple):
    """How the wait for the parts ended."""

    last: Look
    # From the start of the wait until the last look ended, and until the look before it began.
    waited: timedelta
    waited_before: timedelta


def look_at(
    deployment: Deployment, window_id: str, parts: set[Part], now: Callable[[], datetime]
) -> Look:
    began = now()
    posted = parts & deployment.facts.posted_parts(window_id)
    return Look(began, deployment.dead_letters(), len(posted))


def wait_for_parts(
    look: Callable[[], Look],
    first: Look,
    parts: int,
    started: datetime,
    timeout: timedelta,
    patience: Patience,
) -> Wait:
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
    return Wait(last, waited, waited_before)
