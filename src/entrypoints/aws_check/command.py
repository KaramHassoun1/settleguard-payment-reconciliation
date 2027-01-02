"""The command line: its options, the JSON file and the exit status."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from entrypoints.aws_check.measure import FILES, check, new_window
from entrypoints.aws_check.report import one_line, render, render_leftovers, say
from entrypoints.aws_check.stack import DeploymentNotReadyError, connect, find_leftovers
from synthetic.generator import MIN_ROWS

DEFAULT_ROWS = 1_000
DEFAULT_ENVIRONMENT = "dev"
# A close event waits up to 15 minutes between two looks, and a part that failed for 30, so a large
# window takes long even if all is well.
DEFAULT_TIMEOUT_MINUTES = 180


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m entrypoints.aws_check")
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
    left = commands.add_parser("leftovers", help="list what is left of a deleted environment")
    for command in (run, left):
        command.add_argument(
            "--env", default=DEFAULT_ENVIRONMENT, help="the last part of the names of the stacks"
        )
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
            found = find_leftovers(args.env)
            print(render_leftovers(args.env, found))
            return 1 if found else 0
        deployment = connect(args.env)
        window = new_window(args.rows, args.seed, now())
        timeout = timedelta(minutes=args.timeout_minutes)
        report = check(deployment, window, timeout, now, sleep)
    except (BotoCoreError, ClientError, DeploymentNotReadyError) as error:
        say(f"aws_check: {one_line(error)}")
        return 2
    print(render(report, FILES))
    if args.json is not None:
        results = {**asdict(report), "passed": report.passed}
        args.json.write_text(json.dumps(results, indent=2) + "\n")
    return 0 if report.passed else 1
