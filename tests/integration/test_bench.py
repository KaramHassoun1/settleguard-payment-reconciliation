import json
import time
from collections.abc import Iterable, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import PaymentCapturedEvent, SettlementRow, WindowClosedEvent
from domain.models.journal_entry import JournalEntry
from domain.models.payment_card import PaymentCard, PaymentChange
from domain.models.payment_match import ReconciliationException, WindowMatchResult, match_window
from domain.models.waiting_section import SECTIONS, WaitingSection
from domain.models.window_part import WindowPart
from domain.services.overdue_section_service import OverdueSectionService
from domain.services.window_closing_in_parts_service import WindowClosingInPartsService
from domain.services.window_closing_service import WindowClosingService
from domain.services.window_part_posting_service import WindowPartPostingService
from external.dynamodb.adapters.items import from_entry
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.table import create_table
from handlers.bench import command as command_line
from handlers.bench import late, measure, stages, wiring
from handlers.bench.environment import BenchEnvironment
from handlers.bench.report import BenchReport, LatePaymentResult, StageResult
from synthetic.generator import generate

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

    class InOneGo(WindowClosingService):
        def close_window(self, event: WindowClosedEvent) -> bool:
            closes.append(("in one go", event.window_id))
            return super().close_window(event)

    class InParts(WindowClosingInPartsService):
        def close_window(self, event: WindowClosedEvent) -> bool:
            closes.append(("in parts", event.window_id))
            return super().close_window(event)

    monkeypatch.setattr(stages, "WindowClosingService", InOneGo)
    monkeypatch.setattr(stages, "WindowClosingInPartsService", InParts)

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

    class SlowClose(WindowClosingInPartsService):
        def close_window(self, event: WindowClosedEvent) -> bool:
            nonlocal jumped
            jumped += 50 if event.window_id == "sample" else 5000
            return super().close_window(event)

    class SlowPost(WindowPartPostingService):
        def post_part(self, part: WindowPart) -> None:
            nonlocal jumped
            jumped += for_parts[part.index] if part.window_id == "sample" else 5000
            super().post_part(part)

    clock = SimpleNamespace(perf_counter=lambda: time.perf_counter() + jumped)
    monkeypatch.setattr(stages, "time", clock)
    monkeypatch.setattr(stages, "WindowClosingInPartsService", SlowClose)
    monkeypatch.setattr(stages, "WindowPartPostingService", SlowPost)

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

    class Stops(WindowClosingService):
        def close_window(self, event: WindowClosedEvent) -> bool:
            raise failure

    monkeypatch.setattr(wiring, "create_table", remember)
    monkeypatch.setattr(stages, "WindowClosingService", Stops)

    with pytest.raises(failure):
        measure.run(rows=100, post_rows=40, seed=1)

    assert len(tables) == 1
    with pytest.raises(client.exceptions.ResourceNotFoundException):
        client.describe_table(TableName=tables[0])


class SkipsASettlement(LedgerDynamoDbAdapter):
    """Says that one settlement of a window was posted, without writing it."""

    window_id = "sample"
    skipped = False

    def apply_payment_change(self, change: PaymentChange) -> bool:
        settled_by = change.after.settled_by
        if settled_by is not None and settled_by.window_id == self.window_id and not self.skipped:
            self.skipped = True
            return True
        return super().apply_payment_change(change)


class PostsAgain(LedgerDynamoDbAdapter):
    """Writes a second copy of an entry that it is asked to post again."""

    def apply_payment_change(self, change: PaymentChange) -> bool:
        written = super().apply_payment_change(change)
        if not written and change.entry is not None:
            item = from_entry(change.entry)
            copy = {**item, "pk": {"S": f"ENTRY#copy:{change.entry.entry_id}"}}
            self._client.put_item(TableName=self._table, Item=copy)
        return written


class PostsWithoutConditions(LedgerDynamoDbAdapter):
    """Overwrites whatever is there, so a repeated post is a write that adds no entry."""

    def _actions_of(self, change: PaymentChange) -> "Sequence[TransactWriteItemTypeDef]":
        actions = deepcopy(super()._actions_of(change))
        for action in actions:
            if "Put" in action:
                action["Put"].pop("ConditionExpression", None)
                action["Put"].pop("ExpressionAttributeValues", None)
        return actions


class ForgetsTheWaitingList(LedgerDynamoDbAdapter):
    """Posts a payment without its line on the waiting list."""

    def _waiting_actions(
        self, before: PaymentCard, after: PaymentCard
    ) -> "list[TransactWriteItemTypeDef]":
        return []


@pytest.mark.db
def test_a_settlement_that_is_never_written_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", SkipsASettlement)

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
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", PostsAgain)

    report = measure.run(rows=100, post_rows=40, seed=1)

    # Every capture of the repeat window. A payment that is settled is not settled again, as its
    # card says so.
    repeat = generate(1, 40, "repeat", first_ref=81)
    assert report.double_posts == len(repeat.captures) > 30
    assert report.all_entries_posted is True
    assert report.passed is False


@pytest.mark.db
@pytest.mark.parametrize("facts_per_part", [None, 10])
def test_posting_without_conditions_fails_the_run(
    facts_per_part: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", PostsWithoutConditions)

    report = measure.run(rows=100, post_rows=40, seed=1, facts_per_part=facts_per_part)

    # Every entry of the repeat window is written again, over the first copy.
    assert report.double_posts > 40
    assert report.passed is False
    # The ledger looks right afterwards, so no other check notices.
    assert (report.answer_key_ok, report.trial_balance_ok) == (True, True)
    assert report.all_entries_posted is True


@pytest.mark.db
def test_a_payment_that_is_missing_from_the_waiting_list_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", ForgetsTheWaitingList)

    report = measure.run(rows=100, post_rows=40, seed=1)

    assert report.answer_key_ok is False
    assert report.passed is False
    # No other check notices, which is why this one is needed.
    assert (report.trial_balance_ok, report.double_posts) == (True, 0)
    assert report.all_entries_posted is True


@pytest.mark.db
def test_a_matcher_that_leaves_a_paid_payment_waiting_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def leave_one_waiting(
        captures: Iterable[PaymentCapturedEvent], rows: Iterable[SettlementRow]
    ) -> WindowMatchResult:
        result = match_window(captures, rows)
        first, *matches = result.matches
        return replace(result, matches=tuple(matches), waiting=(*result.waiting, first.capture))

    # Only where matching is measured. What the ledger should hold is worked out in `checks`.
    monkeypatch.setattr(measure, "match_window", leave_one_waiting)

    report = measure.run(rows=100, post_rows=40, seed=1)

    assert report.answer_key_ok is False
    assert report.passed is False
    assert (report.trial_balance_ok, report.all_entries_posted) == (True, True)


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
    environment=BenchEnvironment("3.13.0", "test machine", 4, "3.3.2"),
)
LATE = LatePaymentResult(
    payments=40,
    parts=0,
    slowest_close_seconds=0.0,
    slowest_part_seconds=0.0,
    sections=0,
    slowest_section_seconds=0.0,
    settlements=40,
    open_after_payouts=0,
    waiting_after_payouts=0,
    paid_entries_ok=True,
    paid_ok=True,
    flagged=40,
    waiting_after_flags=0,
    flagged_entries_ok=True,
    flagged_ok=True,
)


@pytest.mark.parametrize(
    ("report", "status"),
    [
        (PASSING, 0),
        (replace(PASSING, answer_key_ok=False), 1),
        (replace(PASSING, trial_balance_ok=False), 1),
        (replace(PASSING, double_posts=1), 1),
        (replace(PASSING, posted_entries=195, all_entries_posted=False), 1),
        (replace(PASSING, late=LATE), 0),
        (replace(PASSING, late=replace(LATE, paid_ok=False)), 1),
        (replace(PASSING, late=replace(LATE, flagged_ok=False)), 1),
    ],
)
def test_the_command_writes_json_and_fails_on_a_failed_check(
    report: BenchReport,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command_line, "run", lambda *arguments: report)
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

    def run(
        rows: int,
        post_rows: int,
        seed: int,
        facts_per_part: int | None,
        late_payments: int | None,
    ) -> BenchReport:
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


LATE_STAGES = ["sales", "payouts", "unpaid", "flag"]


@pytest.mark.db
@pytest.mark.parametrize("facts_per_part", [None, 20])
def test_late_payments_are_timed_and_checked(
    facts_per_part: int | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sections: list[int] = []

    class Counted(OverdueSectionService):
        def flag_section(self, section: WaitingSection) -> None:
            sections.append(section.index)
            super().flag_section(section)

    monkeypatch.setattr(late, "OverdueSectionService", Counted)
    path = tmp_path / "report.json"
    options = ["--rows", "100", "--post-rows", "40", "--late-payments", "40", "--json", str(path)]
    if facts_per_part is not None:
        options += ["--facts-per-part", str(facts_per_part)]

    assert command_line.main(options) == 0

    written = json.loads(path.read_text())
    assert list(written["stages"]) == ["generate", "match", "record", "post", *LATE_STAGES]
    for name in LATE_STAGES:
        stage = written["stages"][name]
        assert (stage["rows"], stage["count"]) == (40, 40)
        assert stage["seconds"] > 0
    result = written["late"]
    assert result["payments"] == 40
    assert (result["settlements"], result["flagged"]) == (40, 40)
    assert (result["paid_ok"], result["flagged_ok"]) == (True, True)
    assert (result["open_after_payouts"], result["waiting_after_payouts"]) == (0, 0)
    assert result["waiting_after_flags"] == 0
    assert (result["paid_entries_ok"], result["flagged_entries_ok"]) == (True, True)
    printed = capsys.readouterr().out
    lines = printed.splitlines()
    assert [
        line.split()[0] for line in lines if line.split()[:1] and line.split()[0] in LATE_STAGES
    ] == (LATE_STAGES)
    paid = "40 settlements of 40 expected, 0 open exceptions, 0 waiting, entries as expected"
    assert f"paid later      ok ({paid})" in lines
    flagged = "40 exceptions of 40 expected, 0 waiting, entries as expected"
    assert f"flagged         ok ({flagged})" in lines
    # Each of the three windows has 40 facts.
    if facts_per_part is None:
        assert (result["parts"], result["slowest_part_seconds"]) == (0, 0.0)
        assert (result["sections"], result["slowest_section_seconds"]) == (0, 0.0)
        assert sections == list(range(SECTIONS))
        assert result["slowest_close_seconds"] == 0.0
        assert "slowest section" not in printed
        assert "late close" not in printed
    else:
        assert (result["parts"], result["sections"]) == (6, SECTIONS)
        assert sections == list(range(SECTIONS))
        assert result["slowest_part_seconds"] > 0
        assert result["slowest_section_seconds"] > 0
        assert result["slowest_close_seconds"] > 0
        assert "late close      the slowest took " in printed
        assert "late parts      6, the slowest took " in printed
        assert "sections        16, the slowest section took " in printed


@pytest.mark.db
def test_the_slowest_late_close_part_and_section_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a clock that jumps by known times, far longer than the work itself takes."""
    jumped = 0.0
    for_windows = {"late-sales": 200.0, "late-payouts": 700.0, "late-unpaid": 400.0}

    closes = {"late-sales": 10.0, "late-payouts": 40.0, "late-unpaid": 20.0}

    class SlowClose(WindowClosingInPartsService):
        def close_window(self, event: WindowClosedEvent) -> bool:
            nonlocal jumped
            jumped += closes.get(event.window_id, 5000)
            return super().close_window(event)

    class SlowPost(WindowPartPostingService):
        def post_part(self, part: WindowPart) -> None:
            nonlocal jumped
            jumped += for_windows.get(part.window_id, 5000)
            super().post_part(part)

    class SlowFlag(OverdueSectionService):
        def flag_section(self, section: WaitingSection) -> None:
            nonlocal jumped
            jumped += 900 if section.index == 3 else 100
            super().flag_section(section)

    clock = SimpleNamespace(perf_counter=lambda: time.perf_counter() + jumped)
    monkeypatch.setattr(stages, "time", clock)
    monkeypatch.setattr(late, "time", clock)
    monkeypatch.setattr(stages, "WindowClosingInPartsService", SlowClose)
    monkeypatch.setattr(stages, "WindowPartPostingService", SlowPost)
    monkeypatch.setattr(late, "OverdueSectionService", SlowFlag)

    report = measure.run(rows=100, post_rows=40, seed=1, facts_per_part=100, late_payments=40)

    assert report.late is not None
    assert 40 <= report.late.slowest_close_seconds < 50
    assert 700 <= report.late.slowest_part_seconds < 710
    assert 900 <= report.late.slowest_section_seconds < 910


class SkipsALateSettlement(SkipsASettlement):
    window_id = "late-payouts"


class SkipsAFlag(LedgerDynamoDbAdapter):
    """Says that one payment was flagged, without writing it."""

    skipped = False

    def apply_payment_change(self, change: PaymentChange) -> bool:
        if change.opens is not None and not self.skipped:
            self.skipped = True
            return True
        return super().apply_payment_change(change)


@pytest.mark.db
@pytest.mark.parametrize(
    ("ledger", "paid_ok", "flagged_ok"),
    [(SkipsALateSettlement, False, True), (SkipsAFlag, True, False)],
)
def test_a_late_payment_that_goes_missing_fails_the_run(
    ledger: type[LedgerDynamoDbAdapter],
    paid_ok: bool,
    flagged_ok: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", ledger)
    path = tmp_path / "report.json"
    options = ["--rows", "100", "--post-rows", "40", "--late-payments", "40", "--json", str(path)]

    assert command_line.main(options) == 1

    written = json.loads(path.read_text())
    result = written["late"]
    assert (result["paid_ok"], result["flagged_ok"]) == (paid_ok, flagged_ok)
    assert (result["settlements"], result["flagged"]) == (40 - (not paid_ok), 40 - (not flagged_ok))
    # The sample is untouched, so nothing else notices.
    assert (written["answer_key_ok"], written["all_entries_posted"]) == (True, True)
    assert "FAILED (" in capsys.readouterr().out


class ChangesOneEntry(LedgerDynamoDbAdapter):
    """Writes one entry of a late window otherwise than it was asked to, and still balanced."""

    window_id: str
    changed = False

    def wrong(self, entry: JournalEntry) -> JournalEntry:
        raise NotImplementedError

    def apply_payment_change(self, change: PaymentChange) -> bool:
        entry = change.entry
        if entry and entry.evidence[-1].window_id == self.window_id and not self.changed:
            self.changed = True
            change = replace(change, entry=self.wrong(entry))
        return super().apply_payment_change(change)


class SwapsNetAndFee(ChangesOneEntry):
    window_id = "late-payouts"

    def wrong(self, entry: JournalEntry) -> JournalEntry:
        cash, fees, receivable = entry.lines
        swapped = (
            replace(cash, amount_minor=fees.amount_minor),
            replace(fees, amount_minor=cash.amount_minor),
            receivable,
        )
        return replace(entry, lines=swapped)


class NamesAnotherRow(ChangesOneEntry):
    window_id = "late-payouts"

    def wrong(self, entry: JournalEntry) -> JournalEntry:
        capture, row = entry.evidence
        return replace(entry, evidence=(capture, replace(row, event_id="another")))


class PostsAnotherAmountForAnUnpaidSale(ChangesOneEntry):
    window_id = "late-unpaid"

    def wrong(self, entry: JournalEntry) -> JournalEntry:
        lines = tuple(replace(line, amount_minor=line.amount_minor + 1) for line in entry.lines)
        return replace(entry, lines=lines)


@pytest.mark.db
@pytest.mark.parametrize(
    ("ledger", "paid_ok"),
    [(SwapsNetAndFee, False), (NamesAnotherRow, False), (PostsAnotherAmountForAnUnpaidSale, True)],
)
def test_a_late_entry_that_is_not_as_expected_fails_the_run(
    ledger: type[LedgerDynamoDbAdapter],
    paid_ok: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", ledger)
    path = tmp_path / "report.json"
    options = ["--rows", "100", "--post-rows", "40", "--late-payments", "40", "--json", str(path)]

    assert command_line.main(options) == 1

    result = json.loads(path.read_text())["late"]
    assert (result["paid_ok"], result["paid_entries_ok"]) == (paid_ok, paid_ok)
    assert (result["flagged_ok"], result["flagged_entries_ok"]) == (paid_ok is False,) * 2
    # The counts are all right, so only the entries tell.
    assert (result["settlements"], result["flagged"]) == (40, 40)
    assert "entries differ from the expected" in capsys.readouterr().out


class ListsAnExceptionTwice(LedgerDynamoDbAdapter):
    def list_open_exceptions(self) -> list[ReconciliationException]:
        found = super().list_open_exceptions()
        return found + found[:1]


@pytest.mark.db
def test_an_exception_that_is_listed_twice_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "LedgerDynamoDbAdapter", ListsAnExceptionTwice)

    report = measure.run(rows=100, post_rows=40, seed=1, late_payments=40)

    assert report.late is not None
    assert (report.late.paid_ok, report.late.flagged_ok) == (True, False)
    assert (report.late.flagged, report.late.flagged_entries_ok) == (41, True)
    assert report.passed is False


def test_too_few_late_payments_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError, match="late_payments"):
        measure.run(rows=100, post_rows=40, seed=1, late_payments=19)

    with pytest.raises(SystemExit) as stopped:
        command_line.main(["--late-payments", "19"])

    assert stopped.value.code == 2
    assert "late_payments must be at least 20" in capsys.readouterr().err
