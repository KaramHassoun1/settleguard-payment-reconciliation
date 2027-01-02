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
    """The windows in the ledger, next to what the generated data says they should hold."""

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
class TableWriteReport:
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
class LatePayoutResult:
    """The second window, which pays payments that the first one left waiting."""

    window_id: str
    rows: int
    # Not if the timeout of the run had passed, so that there was no time left for them.
    sent: bool
    posted: bool
    # Whether the timeout of the run left less than their own time limit for them.
    cut_short: bool
    # A dead letter that shows later, while the metrics are waited for, did not end the wait.
    dead_lettered: bool
    # From shortly before its upload until it was seen as posted, or until the wait was given up.
    seconds: float


@dataclass(frozen=True)
class CheckReport:
    # With the next three, all that it takes to generate the window again. Its date is in the ID.
    window_id: str
    rows: int
    seed: int
    first_ref: int
    # Of the first window, repeats included. 0 if a dead-letter queue was not empty before.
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
    # Why some of them were set aside, by the name of the queue. Not all of them say.
    dead_letter_reasons: dict[str, list[str]]
    # None if the first window was given up, or if no payment of it waits.
    late: LatePayoutResult | None
    # Both None if the wait was given up.
    ledger: LedgerResult | None
    writes: TableWriteReport | None

    @property
    def ledger_ok(self) -> bool:
        return self.ledger is not None and self.ledger.digest_ok

    @property
    def passed(self) -> bool:
        balanced = self.ledger is not None and self.ledger.trial_balance_ok
        waiting = self.ledger is not None and self.ledger.waiting_ok
        late = self.late is None or self.late.posted
        return (
            self.posted_parts == self.parts
            and late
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
        *_render_reasons(report),
        *_render_late(report),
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


def _render_reasons(report: CheckReport) -> list[str]:
    lines = []
    for name in report.dead_letters:
        reasons = report.dead_letter_reasons.get(name)
        if reasons is None:
            lines.append(f"reason          {name}: could not be read")
        else:
            lines += [f"reason          {name}: {' '.join(reason.split())}" for reason in reasons]
    return lines


def _render_late(report: CheckReport) -> list[str]:
    late = report.late
    if late is None:
        if report.ledger is not None:
            why = "no payment of the window waits"
        elif report.posted_parts == report.parts:
            why = "a dead letter showed"
        else:
            why = "the window was given up"
        return [f"late payouts    not tried, because {why}"]
    if late.sent:
        posted = "posted" if late.posted else "not posted"
        outcome = f"in window {late.window_id}, {posted} after {late.seconds:.0f} s"
    else:
        outcome = f"for window {late.window_id}, not sent"
    lines = [f"late payouts    {verdict(late.posted)} ({late.rows:,} rows {outcome})"]
    if not late.posted:
        lines.append(f"                {_why_not_posted(late)}")
    return lines


def _why_not_posted(late: LatePayoutResult) -> str:
    if not late.sent:
        return "No time was left for late payouts. Run again with a larger --timeout-minutes."
    if late.dead_lettered:
        # Not every dead letter has a reason: SQS gives none for a message that it moved itself.
        seen = "See the dead letters above and the logs of the functions."
        return f"A dead letter ended the wait. {seen}"
    if late.cut_short:
        return (
            "The timeout of the run left less than 10 minutes for them. Run again with a larger "
            "--timeout-minutes. If that does not help, see the log of the function post-parts."
        )
    return (
        "The log of the function post-parts tells why. Look for a refused dynamodb:DeleteItem, "
        "the right to take a line off the waiting list."
    )


def _render_writes(writes: TableWriteReport) -> list[str]:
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
