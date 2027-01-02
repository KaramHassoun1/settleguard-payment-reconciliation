"""The results of a run, and how they are said."""

from __future__ import annotations

from dataclasses import dataclass, field

from entrypoints.bench.environment import BenchEnvironment
from entrypoints.reports import verdict

# The time limits of the functions that close a window and that post a part. A test compares them
# with the stack.
RECORD_EVENTS_TIMEOUT_SECONDS = 60
POST_PARTS_TIMEOUT_SECONDS = 300
DISCLAIMER = "Local results. Not a measure of AWS throughput."


@dataclass(frozen=True)
class StageResult:
    # Settlement rows in the data set the stage ran on, or late payments of each kind.
    rows: int
    # What the stage handled, in `unit`. The rate is this per second.
    count: int
    unit: str
    seconds: float
    rate: float = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", self.count / self.seconds)


@dataclass(frozen=True)
class LatePaymentResult:
    """What the stages for late payments left, and how long their steps took."""

    # Of each kind: paid in the next window, and never paid.
    payments: int
    # Of the three windows together, 0 if each was closed in one go. The next four are 0 then too.
    parts: int
    # Of `WindowClosingInPartsService` for one of the three windows, with nothing sent to SQS.
    slowest_close_seconds: float
    slowest_part_seconds: float
    # Of the waiting list, for the day message.
    sections: int
    slowest_section_seconds: float
    # After the window that pays: the expected entries, and nothing open or waiting.
    settlements: int
    open_after_payouts: int
    waiting_after_payouts: int
    paid_entries_ok: bool
    paid_ok: bool
    # After the day message: the entries of the sales alone, one exception for each payment that
    # is never paid, and nothing waits.
    flagged: int
    waiting_after_flags: int
    flagged_entries_ok: bool
    flagged_ok: bool


@dataclass(frozen=True)
class BenchReport:
    rows: int
    post_rows: int
    seed: int
    workers: int
    # None if each window was closed in one go, and then the next three are 0.
    facts_per_part: int | None
    # Of the sample window: the wall time of `WindowClosingInPartsService`, with nothing sent to
    # SQS, how many parts it gave, and the wall time of the slowest one.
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
    environment: BenchEnvironment
    # None if no late payments were asked for.
    late: LatePaymentResult | None = None

    @property
    def passed(self) -> bool:
        checks = (self.answer_key_ok, self.trial_balance_ok, self.all_entries_posted)
        late = self.late is None or (self.late.paid_ok and self.late.flagged_ok)
        return all(checks) and late and self.double_posts == 0


def render(report: BenchReport) -> str:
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
            *_render_late(report.late),
            "",
            f"Machine: {env.machine}, {env.cpu_count} CPUs",
            f"Python {env.python}, DynamoDB Local {env.dynamodb_local}",
            f"Run on {report.run_date} (UTC), {report.total_seconds:.0f} seconds in all",
            DISCLAIMER,
        ]
    )


def _render_late(late: LatePaymentResult | None) -> list[str]:
    if late is None:
        return []
    paid = (
        f"{late.settlements:,} settlements of {late.payments:,} expected, "
        f"{late.open_after_payouts:,} open exceptions, {late.waiting_after_payouts:,} waiting, "
        f"{_entries(late.paid_entries_ok)}"
    )
    flagged = (
        f"{late.flagged:,} exceptions of {late.payments:,} expected, "
        f"{late.waiting_after_flags:,} waiting, {_entries(late.flagged_entries_ok)}"
    )
    lines = [
        f"paid later      {verdict(late.paid_ok)} ({paid})",
        f"flagged         {verdict(late.flagged_ok)} ({flagged})",
    ]
    if late.parts:
        limit = f"of the {POST_PARTS_TIMEOUT_SECONDS} s a function has"
        lines += [
            f"late close      the slowest took {late.slowest_close_seconds:.1f} s "
            f"of the {RECORD_EVENTS_TIMEOUT_SECONDS} s a function has, "
            "without sending the parts to SQS",
            f"late parts      {late.parts}, the slowest took {late.slowest_part_seconds:.1f} s "
            f"{limit}",
            f"sections        {late.sections}, the slowest section took "
            f"{late.slowest_section_seconds:.1f} s {limit}",
        ]
    return lines


def _entries(ok: bool) -> str:
    return "entries as expected" if ok else "entries differ from the expected"
