"""Check a deployed stack with a generated window, or list what is left after deleting one.

    python -m settleguard.entrypoints.aws_check run [--rows N] [--seed N] [--stack NAME]
        [--timeout-minutes N] [--json PATH]
    python -m settleguard.entrypoints.aws_check leftovers [--stack NAME]

This calls AWS, with the credentials and the Region of the environment. `run` uploads files to the
stack, waits until every part of the window is posted, and compares the ledger with the expected
one. `leftovers` only reads. The exit status is 0 if the check passed or nothing is left, 1 if it
failed or something is left, and 2 if it could not run.

Use one `run` at a time on a stack, because the write units are counted for the whole table.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from botocore.exceptions import BotoCoreError, ClientError

from settleguard.adapters import aws
from settleguard.adapters.dynamodb.facts import DynamoFactStore
from settleguard.adapters.dynamodb.ledger import DynamoLedger
from settleguard.adapters.s3.files import S3Files
from settleguard.application.codec import to_json
from settleguard.application.parts import split
from settleguard.application.ports import Fact, FactStore, Ledger
from settleguard.domain.digest import ledger_digest
from settleguard.domain.journal import STATUS_CHANGES, Entry, capture_entry, settlement_entry
from settleguard.domain.matching import ReconException, match
from settleguard.entrypoints.reports import balances_to_zero, verdict
from settleguard.synthetic.generator import MIN_ROWS, Dataset, generate

if TYPE_CHECKING:
    from mypy_boto3_cloudformation import CloudFormationClient
    from mypy_boto3_cloudformation.type_defs import StackTypeDef
    from mypy_boto3_cloudwatch import CloudWatchClient
    from mypy_boto3_cloudwatch.type_defs import MetricDataQueryTypeDef
    from mypy_boto3_sqs import SQSClient

DEFAULT_ROWS = 1_000
DEFAULT_STACK = "SettleGuard"
DEFAULT_TIMEOUT_MINUTES = 60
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

# The stack puts this tag on everything in it. The budget has none, because it is meant to stay.
TAG_NAME, TAG_VALUE = "project", "settleguard"

DEAD_LETTER_OUTPUTS = ("FilesDeadLettersUrl", "EventsDeadLettersUrl", "PartsDeadLettersUrl")
# The metrics of the table, by the ID they have in a request.
METRICS = {
    "conflicts": "TransactionConflict",
    "throttled": "WriteThrottleEvents",
    "write_units": "ConsumedWriteCapacityUnits",
}


class CannotRun(Exception):
    """The stack is not there, or not in a state to be checked."""


@dataclass(frozen=True)
class Deployment:
    """What the check needs of a deployed stack."""

    # Writes a file, given its name and lines.
    put: Callable[[str, Iterable[str]], None]
    facts: FactStore
    ledger: Ledger
    # How many messages each dead-letter queue holds, without the empty ones.
    dead_letters: Callable[[], dict[str, int]]
    # The sum of each of METRICS between two times. 0 if there is no data.
    metrics: Callable[[datetime, datetime], Mapping[str, float]]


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


@dataclass(frozen=True)
class Writes:
    """What CloudWatch counted for the table during the run, next to the estimate."""

    # Items refused because another transaction held them. One transaction can count twice.
    conflicts: int
    throttled: int
    # None if CloudWatch does not show any yet, as a run cannot do without them.
    units: int | None
    cost_microdollars: int | None
    estimated_units: int
    estimated_cost_microdollars: int


@dataclass(frozen=True)
class CheckReport:
    window_id: str
    rows: int
    seed: int
    # Repeats included. 0 if a dead-letter queue was not empty before the run.
    uploaded_events: int
    parts: int
    posted_parts: int
    # From the first upload until the last part was seen as posted, or until the wait was given up.
    seconds: float
    # By the name of the queue.
    dead_letters: dict[str, int]
    # Both None if the wait was given up.
    ledger: LedgerResult | None
    writes: Writes | None

    @property
    def ledger_ok(self) -> bool:
        return self.ledger is not None and self.ledger.digest == self.ledger.expected_digest

    @property
    def passed(self) -> bool:
        balanced = self.ledger is not None and self.ledger.trial_balance_ok
        return (
            self.posted_parts == self.parts
            and not self.dead_letters
            and self.ledger_ok
            and balanced
        )


class _Contents(NamedTuple):
    """What a ledger holds of one window."""

    entries: Sequence[Entry]
    statuses: Mapping[str, str]
    exceptions: Sequence[ReconException]


def new_window(rows: int, seed: int, now: datetime) -> Dataset:
    """A window with an ID of its own, and payments that hardly any other run can have used."""
    # Out of ten billion references, of which a window uses fewer than 2 * rows.
    first_ref = secrets.randbelow(10**10 - 2 * rows)
    return generate(seed, rows, f"check-{now:%Y%m%dT%H%M%S.%fZ}", first_ref)


def check(
    deployment: Deployment,
    data: Dataset,
    seed: int,
    timeout: timedelta,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> CheckReport:
    """Upload the window, wait until it is posted, and compare the ledger with the expected one."""
    window_id = data.close.window_id
    parts = set(split(data.close))
    uploaded = posted = 0
    started = now()
    dead_letters = deployment.dead_letters()
    if not dead_letters:
        _say(f"uploading window {window_id}")
        uploaded = _upload(deployment, data, seed)

    waited, said = timedelta(), None
    while not dead_letters and posted < len(parts) and waited < timeout:
        sleep(POLL_SECONDS)
        dead_letters = deployment.dead_letters()
        posted = len(parts & deployment.facts.posted_parts(window_id))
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
        # Only now, so that a message that arrived late cannot go unnoticed.
        dead_letters = deployment.dead_letters()
        ledger = _check_ledger(deployment.ledger, data)
        writes = _writes(deployment.metrics(started, now()), data, ledger.expected_entries)
    return CheckReport(
        window_id=window_id,
        rows=len(data.rows),
        seed=seed,
        uploaded_events=uploaded,
        parts=len(parts),
        posted_parts=posted,
        seconds=waited.total_seconds(),
        dead_letters=dead_letters,
        ledger=ledger,
        writes=writes,
    )


def _upload(deployment: Deployment, data: Dataset, seed: int) -> int:
    """Upload the events with some repeats, shuffled over a few files, and return how many."""
    rng = random.Random(seed)  # noqa: S311 - not a secret, and a seed has to give the same order
    events = data.events()
    events += rng.choices(events, k=len(events) // REPEAT_ONE_IN)
    rng.shuffle(events)
    for number in range(FILES):
        name = f"inbox/{data.close.window_id}-{number + 1}.jsonl"
        deployment.put(name, map(to_json, events[number::FILES]))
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


def _writes(metrics: Mapping[str, float], data: Dataset, expected_entries: int) -> Writes:
    units = round(metrics["write_units"]) or None
    facts = len(data.captures) + len(data.rows)
    estimate = WRITE_UNITS_PER_FACT * facts + WRITE_UNITS_PER_ENTRY * expected_entries
    return Writes(
        conflicts=round(metrics["conflicts"]),
        throttled=round(metrics["throttled"]),
        units=units,
        cost_microdollars=None if units is None else _microdollars(units),
        estimated_units=estimate,
        estimated_cost_microdollars=_microdollars(estimate),
    )


def _microdollars(write_units: int) -> int:
    return write_units * NANODOLLARS_PER_WRITE_UNIT // 1000


def _connect(stack: str) -> Deployment:
    """The ports of a stack, found through its outputs."""
    cloudformation = aws.cloudformation_client()
    description = _find_stack(cloudformation, stack)
    if description is None:
        raise CannotRun(f"there is no stack {stack} in {cloudformation.meta.region_name}")
    outputs = {
        output["OutputKey"]: output["OutputValue"] for output in description.get("Outputs", [])
    }
    missing = {"InboxName", "TableName", *DEAD_LETTER_OUTPUTS} - set(outputs)
    if missing:
        raise CannotRun(
            f"stack {stack} is {description['StackStatus']} "
            f"and has no output {', '.join(sorted(missing))}"
        )
    dynamodb, table = aws.dynamodb_client(), outputs["TableName"]
    sqs, cloudwatch = aws.sqs_client(), aws.cloudwatch_client()
    return Deployment(
        put=S3Files(aws.s3_client(), outputs["InboxName"]).put,
        facts=DynamoFactStore(dynamodb, table),
        ledger=DynamoLedger(dynamodb, table),
        dead_letters=lambda: _count_messages(sqs, [outputs[name] for name in DEAD_LETTER_OUTPUTS]),
        metrics=lambda start, end: _sum_metrics(cloudwatch, table, start, end),
    )


def _find_stack(cloudformation: CloudFormationClient, name: str) -> StackTypeDef | None:
    try:
        return cloudformation.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as error:
        # The same code stands for other mistakes, such as a name that no stack can have.
        problem = error.response["Error"]
        if problem["Code"] == "ValidationError" and "does not exist" in problem["Message"]:
            return None
        raise


def _count_messages(sqs: SQSClient, urls: Iterable[str]) -> dict[str, int]:
    """How many messages each queue holds, by its name, without the empty ones."""
    counts = {}
    for url in urls:
        response = sqs.get_queue_attributes(
            QueueUrl=url,
            # The second one counts messages that somebody is looking at.
            AttributeNames=[
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
            ],
        )
        if count := sum(map(int, response["Attributes"].values())):
            counts[url.rpartition("/")[2]] = count
    return counts


def _sum_metrics(
    cloudwatch: CloudWatchClient, table: str, start: datetime, end: datetime
) -> dict[str, float]:
    queries: list[MetricDataQueryTypeDef] = [
        {
            "Id": id,
            "MetricStat": {
                "Metric": {
                    "Namespace": "AWS/DynamoDB",
                    "MetricName": name,
                    "Dimensions": [{"Name": "TableName", "Value": table}],
                },
                "Period": 60,
                "Stat": "Sum",
            },
        }
        for id, name in METRICS.items()
    ]
    pages = cloudwatch.get_paginator("get_metric_data").paginate(
        MetricDataQueries=queries, StartTime=start, EndTime=end
    )
    sums = dict.fromkeys(METRICS, 0.0)
    for page in pages:
        for result in page["MetricDataResults"]:
            sums[result["Id"]] += sum(result["Values"])
    return sums


def leftovers(stack: str) -> int:
    """Print what is left of the stack in this Region, and return how many things that is."""
    cloudformation = aws.cloudformation_client()
    description = _find_stack(cloudformation, stack)
    tagged = [
        resource["ResourceARN"]
        for page in aws.tagging_client()
        .get_paginator("get_resources")
        .paginate(TagFilters=[{"Key": TAG_NAME, "Values": [TAG_VALUE]}])
        for resource in page["ResourceTagMappingList"]
    ]
    log_groups = [
        group["logGroupName"]
        # Groups that Lambda makes by itself, and those that CloudFormation names.
        for prefix in (f"/aws/lambda/{stack}", f"{stack}-")
        for page in aws.logs_client()
        .get_paginator("describe_log_groups")
        .paginate(logGroupNamePrefix=prefix)
        for group in page["logGroups"]
    ]
    lines = (
        [] if description is None else [f"stack           {stack} ({description['StackStatus']})"]
    )
    lines += [f"tagged          {arn}" for arn in tagged]
    lines += [f"log group       {name}" for name in log_groups]
    for line in lines:
        print(line)
    if tagged:
        print(
            "The tags of deleted resources can linger for a while. If in doubt, look again later."
        )
    if not lines:
        print(f"Nothing is left of {stack} in {cloudformation.meta.region_name}.")
    return len(lines)


def _render(report: CheckReport) -> str:
    if report.uploaded_events:
        source = f"{report.uploaded_events:,} events uploaded in {FILES} files, repeats included."
    else:
        source = "Nothing was uploaded, because a dead-letter queue was not empty."
    parts_ok = report.posted_parts == report.parts
    queues = ", ".join(f"{count:,} in {name}" for name, count in report.dead_letters.items())
    lines = [
        f"Window {report.window_id}: {report.rows:,} rows, seed {report.seed}. {source}",
        "",
        f"parts posted    {verdict(parts_ok)} "
        f"({report.posted_parts} of {report.parts} after {report.seconds:.0f} s)",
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
    if writes.units is None or writes.cost_microdollars is None:
        measured = "not reported by CloudWatch yet"
    else:
        measured = f"{writes.units:,}, which cost {_dollars(writes.cost_microdollars)}"
    return [
        "From CloudWatch, for the whole table during the run:",
        f"conflicts       {writes.conflicts:,}",
        f"throttled       {writes.throttled:,}",
        f"write units     {measured}",
        "",
        f"Estimate, not measured: {writes.estimated_units:,} write units, "
        f"{_dollars(writes.estimated_cost_microdollars)}. "
        "The figures of the design, without conflicts.",
    ]


def _dollars(microdollars: int) -> str:
    """With enough digits to tell small amounts apart."""
    digits = 2 if microdollars >= 1_000_000 else 4
    return f"${microdollars / 1_000_000:,.{digits}f}"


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
    return args


def main(
    argv: Sequence[str] | None = None,
    *,
    now: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parse(argv)
    try:
        if args.command == "leftovers":
            return 1 if leftovers(args.stack) else 0
        deployment = _connect(args.stack)
        data = new_window(args.rows, args.seed, now())
        timeout = timedelta(minutes=args.timeout_minutes)
        report = check(deployment, data, args.seed, timeout, now, sleep)
    except (BotoCoreError, ClientError, CannotRun) as error:
        # Some messages from AWS have several lines.
        _say(f"aws_check: {' '.join(str(error).split())}")
        return 2
    print(_render(report))
    if args.json is not None:
        results = {**asdict(report), "passed": report.passed}
        args.json.write_text(json.dumps(results, indent=2) + "\n")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
