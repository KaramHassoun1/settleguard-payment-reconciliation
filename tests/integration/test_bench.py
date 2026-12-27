import json
from dataclasses import replace
from pathlib import Path

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from settleguard.adapters.dynamodb.client import create_table
from settleguard.entrypoints import bench


@pytest.mark.db
def test_run_reports_every_stage_and_check() -> None:
    report = bench.run(rows=400, post_rows=100, seed=1)

    assert (report.rows, report.post_rows, report.seed) == (400, 100, 1)
    assert report.answer_key_ok is True
    assert report.trial_balance_ok is True
    assert report.double_posts == 0
    assert {name: stage.rows for name, stage in report.stages.items()} == {
        "generate": 400,
        "match": 400,
        "record": 100,
        "post": 100,
    }
    for stage in report.stages.values():
        assert stage.seconds > 0
        assert stage.rate == pytest.approx(stage.count / stage.seconds)


def test_posting_more_rows_than_are_matched_is_refused() -> None:
    with pytest.raises(ValueError, match="post_rows"):
        bench.run(rows=100, post_rows=101, seed=1)


@pytest.mark.db
@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_the_table_is_deleted_when_a_run_is_stopped(
    failure: type[BaseException], client: DynamoDBClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tables: list[str] = []

    def remember(client: DynamoDBClient, name: str) -> None:
        tables.append(name)
        create_table(client, name)

    def stop(*args: object, **kwargs: object) -> bool:
        raise failure

    monkeypatch.setattr(bench, "create_table", remember)
    monkeypatch.setattr(bench, "close_window", stop)

    with pytest.raises(failure):
        bench.run(rows=100, post_rows=40, seed=1)

    assert len(tables) == 1
    with pytest.raises(client.exceptions.ResourceNotFoundException):
        client.describe_table(TableName=tables[0])


PASSING = bench.BenchReport(
    rows=400,
    post_rows=100,
    seed=1,
    workers=8,
    stages={"match": bench.StageResult(rows=400, count=400, unit="rows", seconds=2.0)},
    answer_key_ok=True,
    trial_balance_ok=True,
    double_posts=0,
    environment=bench.Environment("3.13.0", "test machine", 4, "3.3.2"),
)


@pytest.mark.parametrize(
    ("report", "status"),
    [
        (PASSING, 0),
        (replace(PASSING, answer_key_ok=False), 1),
        (replace(PASSING, trial_balance_ok=False), 1),
        (replace(PASSING, double_posts=1), 1),
    ],
)
def test_the_command_writes_json_and_fails_on_a_failed_check(
    report: bench.BenchReport,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(bench, "run", lambda rows, post_rows, seed: report)
    path = tmp_path / "report.json"

    assert bench.main(["--json", str(path)]) == status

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
    assert "Local results. Not a measure of AWS throughput." in capsys.readouterr().out
