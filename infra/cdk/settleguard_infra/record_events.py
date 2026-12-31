"""The function `record_events`, with the queue of the events that it records."""

from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from entrypoints.lambdas import settings
from entrypoints.lambdas.record_events.handler import record_events
from settleguard_infra.part import PartStack
from settleguard_infra.worker import Worker, add_function, add_queues, allow

_WORKER = Worker(
    "RecordEvents",
    record_events,
    timeout_minutes=1,
    batch_size=10,
    max_concurrency=5,
    may_loop=True,
)


class RecordEventsStack(PartStack):
    def __init__(
        self,
        scope: Construct,
        environment: str,
        *,
        alerts: sns.Topic,
        table: dynamodb.Table,
        parts: sqs.IQueue,
    ) -> None:
        super().__init__(scope, environment, "record-events")
        self.queues = add_queues(self, "Events", _WORKER, alerts)
        add_function(
            self,
            _WORKER,
            self.queues.main,
            environment={settings.TABLE_NAME: table.table_name},
            sends_to={
                settings.EVENTS_QUEUE_URL: self.queues.main,
                settings.PARTS_QUEUE_URL: parts,
                settings.EVENTS_DEAD_LETTERS_URL: self.queues.dead_letters,
            },
            permissions=[
                allow(
                    [
                        "dynamodb:GetItem",
                        "dynamodb:Query",
                        "dynamodb:PutItem",
                        "dynamodb:ConditionCheckItem",
                    ],
                    table.table_arn,
                )
            ],
        )
