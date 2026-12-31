import json
import time
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from adapters.dynamodb.client import create_table
from adapters.dynamodb.ledger import DynamoLedger
from application.parts import Part
from application.ports import PostResult
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.close_window import CloseWindow
from application.use_cases.post_part import PostPart
from domain.events import WindowClosed
from domain.journal import Entry
from entrypoints.bench import command as command_line
from entrypoints.bench import measure, wiring
from entrypoints.bench.environment import Environment
from entrypoints.bench.report import BenchReport, StageResult

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef


@pytest.mark.db
def test_run_reports_every_stage_and_check() -> None:
    report = measure.run(rows=400, post_rows=100, seed=1)

    assert (report.rows, report.post_rows, report.seed) == (400, 100, 1)
    assert report.answer_key_ok is True
    assert report.trial_balance_ok is True
    assert report.double_posts == 0
    assert report.all_entries_posted is True
    assert report.posted_entries == report.expected_entries == report.stages["post"].count > 0
    assert (report.repeat_rows, report.match_runs) == (100, 3)
    assert report.run_date == datetime.now(UTC).date().isoformat()
    assert (report.facts_per_part, report.parts) == (None, 0)
    assert (report.close_in_parts_seconds, report.slowest_part_seconds) == (0.0, 0.0)
    assert report.total_seconds > sum(stage.seconds for stage in report.stages.values()) / 3
    assert {name: stage.rows for name, stage in report.stages.items()} == {
        "generate": 400,
        "match": 400,
        "record": 100,
        "post": 100,
    }
    for stage in report.stages.values():
        assert stage.seconds > 0
        assert stage.rate == pytest.approx(stage.count / stage.seconds)


@pytest.mark.db
def test_posting_in_parts_passes_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    closes: list[tuple[str, str]] = []

    class InOneGo(CloseWindow):
        def __call__(self, event: WindowClosed) -> bool:
            closes.append(("in one go", event.window_id))
            return super().__call__(event)

    class InParts(CloseInParts):
        def __call__(self, event: WindowClosed) -> bool:
            closes.append(("in parts", event.window_id))
            return super().__call__(event)

    monkeypatch.setattr(measure, "CloseWindow", InOneGo)
    monkeypatch.setattr(measure, "CloseInParts", InParts)

    report = measure.run(rows=400, post_rows=100, seed=1, facts_per_part=50)

    assert closes == [
        ("in parts", "repeat"),
        ("in parts", "repeat"),
        ("in one go", "repeat"),
        ("in parts", "sample"),
    ]
    assert report.passed
    assert report.double_posts == 0
    assert (report.facts_per_part, report.parts) == (50, 4)
    assert 0 < report.slowest_part_seconds <= report.stages["post"].seconds
    assert 0 < report.close_in_parts_seconds <= report.stages["post"].seconds
    assert report.posted_entries == report.expected_entries == report.stages["post"].count > 0


@pytest.mark.db
def test_the_close_and_the_slowest_part_of_the_sample_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a clock that jumps by known times, far longer than the work itself takes."""
    jumped = 0.0
    for_parts = {0: 200.0, 1: 500.0, 2: 100.0, 3: 300.0}

    class SlowClose(CloseInParts):
        def __call__(self, event: WindowClosed) -> bool:
            nonlocal jumped
            jumped += 50 if event.window_id == "sample" else 5000
            return super().__call__(event)

    class SlowPost(PostPart):
        def __call__(self, part: Part) -> None:
            nonlocal jumped
            jumped += for_parts[part.index] if part.window_id == "sample" else 5000
            super().__call__(part)

    clock = SimpleNamespace(perf_counter=lambda: time.perf_counter() + jumped)
    monkeypatch.setattr(measure, "time", clock)
    monkeypatch.setattr(measure, "CloseInParts", SlowClose)
    monkeypatch.setattr(measure, "PostPart", SlowPost)

    report = measure.run(rows=100, post_rows=40, seed=1, facts_per_part=20)

    assert report.parts == len(for_parts)
    assert 50 <= report.close_in_parts_seconds < 60
    assert 500 <= report.slowest_part_seconds < 510


@pytest.mark.parametrize("facts_per_part", [0, -1])
def test_parts_that_are_too_small_are_refused(
    facts_per_part: int, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(ValueError, match="facts_per_part"):
        measure.run(rows=100, post_rows=40, seed=1, facts_per_part=facts_per_part)

    with pytest.raises(SystemExit) as stopped:
        command_line.main(["--facts-per-part", str(facts_per_part)])

    assert stopped.value.code == 2
    assert "facts_per_part must be at least 1" in capsys.readouterr().err


def test_posting_more_rows_than_are_matched_is_refused() -> None:
    with pytest.raises(ValueError, match="post_rows"):
        measure.run(rows=100, post_rows=101, seed=1)


@pytest.mark.db
@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_the_table_is_deleted_when_a_run_is_stopped(
    failure: type[BaseException], client: DynamoDBClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tables: list[str] = []

    def remember(client: DynamoDBClient, name: str) -> None:
        tables.append(name)
        create_table(client, name)

    class Stops(CloseWindow):
        def __call__(self, event: WindowClosed) -> bool:
            raise failure

    monkeypatch.setattr(wiring, "create_table", remember)
    monkeypatch.setattr(measure, "CloseWindow", Stops)

    with pytest.raises(failure):
        measure.run(rows=100, post_rows=40, seed=1)

    assert len(tables) == 1
    with pytest.raises(client.exceptions.ResourceNotFoundException):
        client.describe_table(TableName=tables[0])


class SkipsASettlement(DynamoLedger):
    """Says that one settlement of the sample was posted, without writing it."""

    skipped = False

    def post(self, entry: Entry) -> PostResult:
        sample = entry.evidence[0].event_id.startswith("sample-")
        if sample and entry.kind == "settlement" and not self.skipped:
            self.skipped = True
            return PostResult.POSTED
        return super().post(entry)


class PostsAgain(DynamoLedger):
    """Writes a second copy of an entry that it is asked to post again."""

    def post(self, entry: Entry) -> PostResult:
        result = super().post(entry)
        if result is PostResult.ALREADY_POSTED:
            key = {"pk": {"S": f"ENTRY#{entry.entry_id}"}, "sk": {"S": "ENTRY"}}
            item = self._client.get_item(TableName=self._table, Key=key)["Item"]
            copy = {**item, "pk": {"S": f"ENTRY#copy:{entry.entry_id}"}}
            self._client.put_item(TableName=self._table, Item=copy)
        return result


class PostsWithoutConditions(DynamoLedger):
    """Overwrites whatever is there, so a repeated post is a write that adds no entry."""

    def _actions(self, entry: Entry) -> "Sequence[TransactWriteItemTypeDef]":
        put, update = deepcopy(super()._actions(entry))
        del put["Put"]["ConditionExpression"]
        del update["Update"]["ConditionExpression"]
        update["Update"]["ExpressionAttributeValues"] = {
            ":after": update["Update"]["ExpressionAttributeValues"][":after"],
            ":ref": {"S": entry.payment_ref},
        }
        return [put, update]


@pytest.mark.db
def test_a_settlement_that_is_never_written_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wiring, "DynamoLedger", SkipsASettlement)

    report = measure.run(rows=100, post_rows=40, seed=1)

    assert report.posted_entries == report.expected_entries - 1
    assert report.all_entries_posted is False
    assert report.passed is False
    # No other check notices, which is why this one is needed.
    assert (report.answer_key_ok, report.trial_balance_ok, report.double_posts) == (True, True, 0)


@pytest.mark.db
def test_an_entry_posted_twice_is_counted_and_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wiring, "DynamoLedger", PostsAgain)

    report = measure.run(rows=100, post_rows=40, seed=1)

    # Every entry of the repeat window, which is as large as the sample here.
    assert report.double_posts > 40
    assert report.all_entries_posted is True
    assert report.passed is False


@pytest.mark.db
@pytest.mark.parametrize("facts_per_part", [None, 10])
def test_posting_without_conditions_fails_the_run(
    facts_per_part: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiring, "DynamoLedger", PostsWithoutConditions)

    report = measure.run(rows=100, post_rows=40, seed=1, facts_per_part=facts_per_part)

    # Every entry of the repeat window is written again, over the first copy.
    assert report.double_posts > 40
    assert report.passed is False
    # The ledger looks right afterwards, so no other check notices.
    assert (report.answer_key_ok, report.trial_balance_ok) == (True, True)
    assert report.all_entries_posted is True


PASSING = BenchReport(
    rows=400,
    post_rows=100,
    seed=1,
    workers=8,
    facts_per_part=None,
    close_in_parts_seconds=0.0,
    parts=0,
    slowest_part_seconds=0.0,
    repeat_rows=100,
    match_runs=3,
    run_date="2026-12-27",
    total_seconds=3.5,
    stages={"match": StageResult(rows=400, count=400, unit="rows", seconds=2.0)},
    answer_key_ok=True,
    trial_balance_ok=True,
    double_posts=0,
    expected_entries=196,
    posted_entries=196,
    all_entries_posted=True,
    environment=Environment("3.13.0", "test machine", 4, "3.3.2"),
)


@pytest.mark.parametrize(
    ("report", "status"),
    [
        (PASSING, 0),
        (replace(PASSING, answer_key_ok=False), 1),
        (replace(PASSING, trial_balance_ok=False), 1),
        (replace(PASSING, double_posts=1), 1),
        (replace(PASSING, posted_entries=195, all_entries_posted=False), 1),
    ],
)
def test_the_command_writes_json_and_fails_on_a_failed_check(
    report: BenchReport,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command_line, "run", lambda rows, post_rows, seed, facts_per_part: report)
    path = tmp_path / "report.json"

    assert command_line.main(["--json", str(path)]) == status

    written = json.loads(path.read_text())
    assert written["stages"]["match"] == {
        "rows": 400,
        "count": 400,
        "unit": "rows",
        "seconds": 2.0,
        "rate": 200.0,
    }
    assert written["environment"]["dynamodb_local"] == "3.3.2"
    assert written["double_posts"] == report.double_posts
    assert written["all_entries_posted"] is report.all_entries_posted
    assert (written["expected_entries"], written["posted_entries"]) == (196, report.posted_entries)
    assert (written["run_date"], written["total_seconds"]) == ("2026-12-27", 3.5)
    assert (written["repeat_rows"], written["match_runs"]) == (100, 3)
    printed = capsys.readouterr().out
    assert "\nclose " not in printed
    assert "\nparts " not in printed
    assert "Local results. Not a measure of AWS throughput." in printed
    verdict = "ok" if report.all_entries_posted else "FAILED"
    assert f"entries posted  {verdict} ({report.posted_entries} of 196 expected)" in printed


def test_the_command_reports_the_close_and_the_slowest_part(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[int | None] = []
    report = replace(
        PASSING,
        facts_per_part=10_000,
        close_in_parts_seconds=4.26,
        parts=40,
        slowest_part_seconds=6.08,
    )

    def run(rows: int, post_rows: int, seed: int, facts_per_part: int | None) -> BenchReport:
        asked.append(facts_per_part)
        return report

    monkeypatch.setattr(command_line, "run", run)

    path = tmp_path / "report.json"

    assert command_line.main(["--facts-per-part", "10000", "--json", str(path)]) == 0

    assert asked == [10_000]
    written = json.loads(path.read_text())
    assert (written["close_in_parts_seconds"], written["slowest_part_seconds"]) == (4.26, 6.08)
    printed = capsys.readouterr().out.splitlines()
    close = "close           4.3 s of the 60 s a function has, without sending the parts to SQS"
    assert close in printed
    assert "parts           40, the slowest took 6.1 s of the 300 s a function has" in printed
