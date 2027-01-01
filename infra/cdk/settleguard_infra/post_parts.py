"""The function `post_parts`, with the queue of its parts and sections."""

from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_sns as sns
from constructs import Construct

from entrypoints.lambdas import settings
from entrypoints.lambdas.post_parts.handler import post_parts
from settleguard_infra.part import PartStack
from settleguard_infra.worker import Worker, add_function, add_queues, allow

_WORKER = Worker("PostParts", post_parts, timeout_minutes=5, batch_size=1, max_concurrency=3)


class PostPartsStack(PartStack):
    def __init__(
        self,
        scope: Construct,
        environment: str,
        *,
        alerts: sns.Topic,
        table: dynamodb.Table,
        waiting_days: int,
    ) -> None:
        super().__init__(scope, environment, "post-parts")
        self.queues = add_queues(self, "Parts", _WORKER, alerts)
        add_function(
            self,
            _WORKER,
            self.queues.main,
            environment={
                settings.TABLE_NAME: table.table_name,
                settings.WAITING_DAYS: str(waiting_days),
            },
            sends_to={settings.PARTS_DEAD_LETTERS_URL: self.queues.dead_letters},
            permissions=[
                allow(
                    ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"],
                    table.table_arn,
                ),
                # Takes a line off the waiting list, inside a transaction. Entries, cards and
                # exceptions have other keys, so they cannot be deleted. Only AWS can show that
                # the condition works as documented.
                allow(
                    ["dynamodb:DeleteItem"],
                    table.table_arn,
                    conditions={
                        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["WAITING#*"]},
                        # `ForAllValues` holds for a request without keys.
                        "Null": {"dynamodb:LeadingKeys": "false"},
                    },
                ),
            ],
        )
