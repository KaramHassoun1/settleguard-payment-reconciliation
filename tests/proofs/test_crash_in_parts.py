"""A Lambda handler killed with SIGKILL, and given its message again, never posts twice.

The worker closes a window in parts and posts them, with the real handlers. The kill is real, and
everything that is checked after it is read from the table and the queue files.
"""

import json
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Literal, NamedTuple

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.message_codec import event_to_json, part_from_json
from domain.models.payment_match import match_window
from domain.models.window_part import WindowPart, split_window
from domain.services.fact_recording_service import FactRecordingService
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.sqlite.adapters.message_sqlite_adapter import MessageSqliteAdapter
from synthetic.generator import generate
from tests.assembly import build_window_closing_service
from tests.conftest import temporary_table
from tests.fakes import digest_of, facts_of
from tests.proofs.crash_lambda_worker import DEAD_LETTERS, EVENTS, FACTS_PER_PART, PARTS
from tests.proofs.killing import (
    assert_balanced_and_settled_once,
    kill_worker,
    run_worker,
    stored_messages,
)

pytestmark = pytest.mark.db

DATA = generate(5, 30)
EVERY_PART = split_window(DATA.close, FACTS_PER_PART)


class Reference(NamedTuple):
    """What a run that was never killed leaves behind."""

    digest: str
    entry_count: int
    calls: Counter[str]


def worker_arguments(queues: Path, table: str, point: str, nth: int) -> list[object]:
    return ["-m", "tests.proofs.crash_lambda_worker", queues, table, point, nth]


def prepare(client: DynamoDBClient, table: str, queues: Path) -> None:
    """Record every fact, and put the close event on its queue."""
    facts = FactDynamoDbAdapter(client, table)
    for fact in facts_of(DATA):
        assert FactRecordingService(facts).record_fact(fact)
    with closing(MessageSqliteAdapter(queues / EVENTS)) as events:
        events.send([event_to_json(DATA.close)])


@pytest.fixture(scope="module")
def reference(client: DynamoDBClient, tmp_path_factory: pytest.TempPathFactory) -> Reference:
    # The kills at the second and at the last call differ only with more than two parts.
    assert len(EVERY_PART) > 2

    with temporary_table(client) as table:
        facts, ledger = FactDynamoDbAdapter(client, table), LedgerDynamoDbAdapter(client, table)
        for fact in facts_of(DATA):
            assert FactRecordingService(facts).record_fact(fact)
        assert build_window_closing_service(facts, ledger).close_window(DATA.close)
        assert set(ledger.list_open_exceptions()) == DATA.answer_key
        digest, entry_count = digest_of(ledger), len(ledger.list_entries())

    queues = tmp_path_factory.mktemp("reference")
    with temporary_table(client) as table:
        prepare(client, table, queues)
        worker = run_worker(worker_arguments(queues, table, "none", 0))
        assert worker.returncode == 0, worker.stderr
        assert digest_of(LedgerDynamoDbAdapter(client, table)) == digest
    return Reference(digest, entry_count, Counter(json.loads(worker.stdout)))


class Crash:
    """One table and its queues, the worker that is killed on them and the one that finishes."""

    def __init__(
        self, client: DynamoDBClient, table: str, queues: Path, reference: Reference
    ) -> None:
        prepare(client, table, queues)
        self.facts = FactDynamoDbAdapter(client, table)
        self.ledger = LedgerDynamoDbAdapter(client, table)
        self.queues = queues
        self._table = table
        self._reference = reference

    def kill(self, point: str, nth: int | Literal["last"]) -> int:
        """Returns the number of the call that the worker was killed at."""
        call = self._reference.calls[point] if nth == "last" else nth
        kill_worker(worker_arguments(self.queues, self._table, point, call))
        return call

    def entries_of(self, part: WindowPart) -> int:
        """How many entries the part gives, worked out from its facts."""
        result = match_window(*self.facts.list_facts_for_part(part))
        return len(result.postable_captures) + len(result.matches)

    def part_in_flight(self) -> WindowPart:
        """The part that the killed worker held: the first on the queue that is not recorded."""
        posted = self.facts.list_posted_parts(DATA.close.window_id)
        held = next(part for part in EVERY_PART if part not in posted)
        with closing(MessageSqliteAdapter(self.queues / PARTS)) as parts:
            # Opening the queue released the message, as the next worker would.
            message = parts.receive_message()
        assert message is not None
        assert part_from_json(message.body) == held
        return held

    def finish_and_check(self) -> None:
        """Start a worker that is left alone, and check that nothing was lost or posted twice."""
        worker = run_worker(worker_arguments(self.queues, self._table, "none", 0))
        assert worker.returncode == 0, worker.stderr

        entries = self.ledger.list_entries()
        # Before the digest, so that a double post is reported as one.
        assert len(entries) == self._reference.entry_count
        assert digest_of(self.ledger) == self._reference.digest
        assert set(self.ledger.list_open_exceptions()) == DATA.answer_key
        assert_balanced_and_settled_once(entries)
        assert self.facts.list_posted_parts(DATA.close.window_id) == set(EVERY_PART)

        for name in (EVENTS, PARTS, DEAD_LETTERS):
            with closing(MessageSqliteAdapter(self.queues / name)) as queue:
                assert queue.pending() == 0, name
                assert queue.dead_letters() == [], name


@pytest.fixture
def crash(client: DynamoDBClient, table_name: str, tmp_path: Path, reference: Reference) -> Crash:
    return Crash(client, table_name, tmp_path, reference)


def assert_killed_while_posting(crash: Crash) -> None:
    """The close is done with, and the queue holds the parts that are not recorded."""
    recorded = len(crash.facts.list_posted_parts(DATA.close.window_id))
    assert stored_messages(crash.queues / EVENTS) == Counter()
    assert stored_messages(crash.queues / PARTS) == Counter(
        {"in flight": 1, "waiting": len(EVERY_PART) - recorded - 1}
    )


@pytest.mark.parametrize("point", ["before_post", "after_post"])
@pytest.mark.parametrize("nth", [1, 7, "last"])
def test_a_part_killed_and_delivered_again_gives_the_same_ledger(
    point: str, nth: int | Literal["last"], crash: Crash
) -> None:
    call = crash.kill(point, nth)

    assert len(crash.ledger.list_entries()) == (call - 1 if point == "before_post" else call)
    assert_killed_while_posting(crash)
    crash.finish_and_check()


@pytest.mark.parametrize("nth", [1, "last"])
def test_a_part_killed_before_it_is_recorded_is_posted_once(
    nth: int | Literal["last"], crash: Crash
) -> None:
    call = crash.kill("before_mark", nth)

    posted = crash.facts.list_posted_parts(DATA.close.window_id)
    assert len(posted) == call - 1
    assert_killed_while_posting(crash)
    # Every entry of the part is written, although the part is not recorded.
    written = sum(map(crash.entries_of, [*posted, crash.part_in_flight()]))
    assert len(crash.ledger.list_entries()) == written
    crash.finish_and_check()


@pytest.mark.parametrize("nth", [1, 2, "last"])
def test_a_close_killed_while_sending_its_parts_gives_the_same_ledger(
    nth: int | Literal["last"], crash: Crash
) -> None:
    call = crash.kill("after_send", nth)

    assert crash.facts.find_window_closed_event(DATA.close.window_id) == DATA.close
    assert stored_messages(crash.queues / EVENTS) == Counter({"in flight": 1})
    assert stored_messages(crash.queues / PARTS) == Counter({"waiting": call})
    assert crash.ledger.list_entries() == []
    crash.finish_and_check()
