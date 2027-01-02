"""The roles in the stack against the calls that the handlers make."""

from collections.abc import Sequence
from datetime import date, timedelta
from fnmatch import fnmatchcase
from typing import Any

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from domain.models.events import DayStartedEvent, Notice, PaymentCapturedEvent, SettlementRow
from domain.models.message_codec import event_to_json
from domain.models.payment_match import build_missing_in_settlement_exception
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import SECTIONS, WAITING_DAYS
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.items import waiting_key
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.dynamodb.adapters.notice_dynamodb_adapter import NoticeDynamoDbAdapter
from external.dynamodb.client.local import build_local_dynamodb_client
from handlers.lambdas.batch import SqsEvent
from handlers.lambdas.post_parts.post_parts import handle_parts
from handlers.lambdas.record_events.record_events import handle_events
from synthetic.generator import generate
from tests.assembly import build_event_delivery_service, build_window_part_delivery_service
from tests.fakes import MessageInMemoryAdapter, facts_of, window_of
from tests.infra.synthesized import SynthesizedStacks, key
from tests.simulated_aws import sqs_record

# A transaction needs the permission of every action in it, and none of its own.
IN_A_TRANSACTION = {
    "Put": "PutItem",
    "Update": "UpdateItem",
    "Delete": "DeleteItem",
    "ConditionCheck": "ConditionCheckItem",
}


def recording(client: DynamoDBClient) -> tuple[DynamoDBClient, set[str], list[Any]]:
    """A client of its own, the permissions that its calls need on AWS so far, and the keys of the
    items that they delete."""
    used: set[str] = set()
    deleted: list[Any] = []

    def record(params: Any, model: Any, **_: Any) -> None:
        if model.name == "DeleteItem":
            deleted.append(params["Key"])
        if model.name == "TransactWriteItems":
            deleted.extend(a["Delete"]["Key"] for a in params["TransactItems"] if "Delete" in a)
            kinds = {kind for action in params["TransactItems"] for kind in action}
            used.update(f"dynamodb:{IN_A_TRANSACTION[kind]}" for kind in kinds)
        else:
            used.add(f"dynamodb:{model.name}")

    own = build_local_dynamodb_client(client.meta.endpoint_url)
    own.meta.events.register("before-parameter-build.dynamodb", record)
    return own, used, deleted


def batch(bodies: Sequence[str]) -> SqsEvent:
    return {"Records": [sqs_record(f"m{n}", body) for n, body in enumerate(bodies)]}


def dynamodb_actions(system: SynthesizedStacks, function: str) -> set[str]:
    actions = set().union(*system.allowed(system.role(function)).values())
    return {action for action in actions if action.startswith("dynamodb:")}


def waiting_lines_condition(system: SynthesizedStacks) -> list[str]:
    """The partition keys that `post_parts` may delete."""
    [condition] = [
        statement["Condition"]
        for statement in system.statements(system.role("post_parts"))
        if "Condition" in statement
    ]
    patterns: list[str] = condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    return patterns


@pytest.mark.db
def test_the_roles_allow_exactly_the_calls_that_the_handlers_make(
    client: DynamoDBClient, table_name: str, system: SynthesizedStacks
) -> None:
    events_client, used_by_events, deleted_by_events = recording(client)
    parts_client, used_by_parts, deleted_by_parts = recording(client)
    facts = FactDynamoDbAdapter(events_client, table_name)
    facts_for_parts = FactDynamoDbAdapter(parts_client, table_name)
    ledger = LedgerDynamoDbAdapter(parts_client, table_name)
    waiting, parts, dead_letters = (
        MessageInMemoryAdapter(),
        MessageInMemoryAdapter(),
        MessageInMemoryAdapter(),
    )
    data = generate(1, 20)
    calendar = CalendarDynamoDbAdapter(events_client, table_name)
    calendar_for_parts = CalendarDynamoDbAdapter(parts_client, table_name)
    event_delivery_service = build_event_delivery_service(
        facts,
        waiting,
        parts,
        dead_letters,
        calendar=calendar,
        notices=NoticeDynamoDbAdapter(events_client, table_name),
    )
    window_part_delivery_service = build_window_part_delivery_service(
        facts_for_parts, ledger, dead_letters, calendar=calendar_for_parts
    )

    # A window with every kind of problem. Then everything again, as SQS may deliver it twice.
    for _ in range(2):
        for events in ([data.close], facts_of(data), [data.close]):
            response = handle_events(
                batch([event_to_json(event) for event in events]), event_delivery_service
            )
            assert response == {"batchItemFailures": []}
        bodies = [message.body for message in parts.messages]
        response = handle_parts(batch(bodies), window_part_delivery_service)
        assert response == {"batchItemFailures": []}

    # The first close event came too early, and the window was posted.
    assert len(waiting.messages) == 1
    posted = FactDynamoDbAdapter(client, table_name).list_posted_parts(data.close.window_id)
    assert len(posted) == len(parts.messages) == 1
    assert not dead_letters.messages

    # A notice, which may come twice as well.
    notice = Notice("N-12", date(2027, 1, 1), "New fee", "The fee for EUR is 3.1% + 0.30.")
    for _ in range(2):
        assert handle_events(batch([event_to_json(notice)]), event_delivery_service) == {
            "batchItemFailures": []
        }
    assert NoticeDynamoDbAdapter(client, table_name).list_newest_notices(None, None, 10) == [notice]
    assert not dead_letters.messages

    # Three payments without a row. A later window pays one and has a wrong row for another, and the
    # day message flags the third, with those of the first window that still wait.
    sale_date = data.close.window_date
    unpaid = [
        PaymentCapturedEvent(f"c{n}", "w0", make_ref(1000 + n), 1000, "USD", 30) for n in range(3)
    ]
    late, wrong, flagged = unpaid
    rows = [
        SettlementRow("r1", "w2", late.payment_ref, 1000, 30, 970, "USD"),
        SettlementRow("r2", "w2", wrong.payment_ref, 900, 30, 870, "USD"),
    ]
    day = DayStartedEvent(sale_date + timedelta(days=WAITING_DAYS))
    windows = [
        window_of("w0", sale_date, unpaid),
        window_of("w2", sale_date + timedelta(days=1), rows),
    ]
    for messages in (*windows, [day]):
        sent = len(parts.messages)
        for event in messages:
            response = handle_events(batch([event_to_json(event)]), event_delivery_service)
            assert response == {"batchItemFailures": []}
        bodies = [message.body for message in parts.messages[sent:]]
        assert handle_parts(batch(bodies), window_part_delivery_service) == {
            "batchItemFailures": []
        }
    assert len(bodies) == SECTIONS
    assert not dead_letters.messages
    exceptions = LedgerDynamoDbAdapter(client, table_name).list_open_exceptions()
    assert build_missing_in_settlement_exception(flagged) in exceptions
    assert build_missing_in_settlement_exception(late) not in exceptions
    assert build_missing_in_settlement_exception(wrong) not in exceptions

    # Every line that left the list and nothing else, each with a key that the role may delete.
    taken_off = {*unpaid, *data.waiting}
    expected = [waiting_key(capture.payment_ref, sale_date) for capture in taken_off]
    assert data.waiting
    assert {key(k) for k in deleted_by_parts} == {key(k) for k in expected}
    assert not deleted_by_events
    [pattern] = waiting_lines_condition(system)
    assert all(fnmatchcase(k["pk"]["S"], pattern) for k in deleted_by_parts)

    assert used_by_events == dynamodb_actions(system, "record_events")
    assert used_by_parts == dynamodb_actions(system, "post_parts")
    assert dynamodb_actions(system, "split_files") == set()
