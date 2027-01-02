"""The command line: its options, the JSON file and the exit status."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from entrypoints.bench.measure import check_sizes, run
from entrypoints.bench.report import render

DEFAULT_ROWS = 200_000
DEFAULT_POST_ROWS = 20_000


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
    parser.add_argument(
        "--late-payments",
        type=int,
        help="also settle this many payments a window late, and flag as many that are never paid",
    )
    parser.add_argument("--json", type=Path, help="also write the results to this file")
    args = parser.parse_args(argv)
    try:
        check_sizes(args.rows, args.post_rows, args.facts_per_part, args.late_payments)
    except ValueError as error:
        parser.error(str(error))

    report = run(args.rows, args.post_rows, args.seed, args.facts_per_part, args.late_payments)
    print(render(report))
    if args.json is not None:
        args.json.write_text(json.dumps(asdict(report), indent=2) + "\n")
    return 0 if report.passed else 1
