"""The roles in the stack against the calls that the handlers make."""

from collections.abc import Sequence
from typing import Any

import pytest
from mypy_boto3_dynamodb import DynamoDBClient

from adapters.dynamodb.calendar import DynamoCalendar
from adapters.dynamodb.client import make_client
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from application.codec import to_json
from entrypoints.lambdas.batch import SqsEvent
from entrypoints.lambdas.post_parts.handler import handle_parts
from entrypoints.lambdas.record_events.handler import handle_events
from synthetic.generator import generate
from tests.assembly import deliver_event, deliver_part
from tests.fakes import RecordingSender, facts_of
from tests.infra.synthesized import SynthesizedStacks
from tests.simulated_aws import sqs_record

# A transaction needs the permission of every action in it, and none of its own.
IN_A_TRANSACTION = {
    "Put": "PutItem",
    "Update": "UpdateItem",
    "Delete": "DeleteItem",
    "ConditionCheck": "ConditionCheckItem",
}


def recording(client: DynamoDBClient) -> tuple[DynamoDBClient, set[str]]:
    """A client of its own, and the permissions that its calls need on AWS so far."""
    used: set[str] = set()

    def record(params: Any, model: Any, **_: Any) -> None:
        if model.name == "TransactWriteItems":
            kinds = {kind for action in params["TransactItems"] for kind in action}
            used.update(f"dynamodb:{IN_A_TRANSACTION[kind]}" for kind in kinds)
        else:
            used.add(f"dynamodb:{model.name}")

    own = make_client(client.meta.endpoint_url)
    own.meta.events.register("before-parameter-build.dynamodb", record)
    return own, used


def batch(bodies: Sequence[str]) -> SqsEvent:
    return {"Records": [sqs_record(f"m{n}", body) for n, body in enumerate(bodies)]}


def dynamodb_actions(system: SynthesizedStacks, function: str) -> set[str]:
    actions = set().union(*system.allowed(system.role(function)).values())
    return {action for action in actions if action.startswith("dynamodb:")}


@pytest.mark.db
def test_the_roles_allow_exactly_the_calls_that_the_handlers_make(
    client: DynamoDBClient, table_name: str, system: SynthesizedStacks
) -> None:
    events_client, used_by_events = recording(client)
    parts_client, used_by_parts = recording(client)
    facts = DynamoFactStore(events_client, table_name)
    facts_for_parts = DynamoFactStore(parts_client, table_name)
    ledger = DynamoLedger(parts_client, table_name)
    waiting, parts, dead_letters = RecordingSender(), RecordingSender(), RecordingSender()
    data = generate(1, 20)
    calendar = DynamoCalendar(events_client, table_name)
    calendar_for_parts = DynamoCalendar(parts_client, table_name)
    record = deliver_event(facts, waiting, parts, dead_letters, calendar=calendar)
    post = deliver_part(facts_for_parts, ledger, dead_letters, calendar=calendar_for_parts)

    # A window with every kind of problem. Then everything again, as SQS may deliver it twice.
    for _ in range(2):
        for events in ([data.close], facts_of(data), [data.close]):
            response = handle_events(batch([to_json(event) for event in events]), record)
            assert response == {"batchItemFailures": []}
        bodies = [message.body for message in parts.messages]
        response = handle_parts(batch(bodies), post)
        assert response == {"batchItemFailures": []}

    # The first close event came too early, and the window was posted.
    assert len(waiting.messages) == 1
    posted = DynamoFactStore(client, table_name).posted_parts(data.close.window_id)
    assert len(posted) == len(parts.messages) == 1
    assert not dead_letters.messages

    assert used_by_events == dynamodb_actions(system, "record_events")
    assert used_by_parts == dynamodb_actions(system, "post_parts")
    assert dynamodb_actions(system, "split_files") == set()
