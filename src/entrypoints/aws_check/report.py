"""The results of a check, and how they are said."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from entrypoints.reports import verdict

if TYPE_CHECKING:
    from entrypoints.aws_check.stack import Leftovers


@dataclass(frozen=True)
class LedgerResult:
    """The window in the ledger, next to what the matcher gives for the generated data."""

    expected_digest: str
    digest: str
    expected_entries: int
    entries: int
    expected_exceptions: int
    exceptions: int
    # The payments of the window that should wait for a payout, and that do.
    expected_waiting: int
    waiting: int
    # Whether they are the same payments, which the two numbers alone do not tell.
    waiting_ok: bool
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
    # The Region whose price both costs use.
    price_region: str


@dataclass(frozen=True)
class CheckReport:
    # With the next three, all that it takes to generate the window again. Its date is in the ID.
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
        waiting = self.ledger is not None and self.ledger.waiting_ok
        return (
            self.posted_parts == self.parts
            and not self.dead_letters
            and self.ledger_ok
            and balanced
            and waiting
        )


def describe(window_id: str, rows: int, seed: int, first_ref: int) -> str:
    """All that it takes to generate a window again."""
    return f"{window_id}: {rows:,} rows, seed {seed}, first reference {first_ref}"


def render(report: CheckReport, files: int) -> str:
    window = describe(report.window_id, report.rows, report.seed, report.first_ref)
    if report.uploaded_events:
        source = f"{report.uploaded_events:,} events uploaded in {files} files, repeats included."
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
            f"waiting list    {verdict(ledger.waiting_ok)} "
            f"({ledger.waiting:,} payments of {ledger.expected_waiting:,} expected)",
        ]
    if report.writes is not None:
        lines += ["", *_render_writes(report.writes)]
    return "\n".join([*lines, "", f"Result: {'passed' if report.passed else 'FAILED'}"])


def _render_writes(writes: Writes) -> list[str]:
    units = _or_not_reported(writes.units)
    if writes.cost_microdollars is not None:
        cost = _dollars(writes.cost_microdollars)
        units += f", or {cost} for writes alone at the price of {writes.price_region}"
    return [
        "From CloudWatch, for the whole table during the run:",
        f"conflicts       {_or_not_reported(writes.conflicts)}",
        f"throttled       {_or_not_reported(writes.throttled)}",
        f"write units     {units}",
        *([f"reason          {writes.problem}"] if writes.problem else []),
        "",
        f"Estimate, not measured: {writes.estimated_units:,} write units, or "
        f"{_dollars(writes.estimated_cost_microdollars)} at the price of {writes.price_region}. "
        "The figures of the design, without conflicts.",
    ]


def _or_not_reported(count: int | None) -> str:
    return "not reported" if count is None else f"{count:,}"


def render_leftovers(environment: str, found: Leftovers) -> str:
    if not found:
        return f"Nothing is left of the environment {environment} in {found.region}."
    lines = [f"stack           {name} ({status})" for name, status in found.stacks.items()]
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


def one_line(error: Exception) -> str:
    """Some messages from AWS have several lines."""
    return " ".join(str(error).split())


def say(progress: str) -> None:
    print(progress, file=sys.stderr, flush=True)
