"""The function `record_events`, with the queue of the events that it records.

The schedule that starts each day writes to that queue, so it is here too.
"""

import json

from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from entrypoints.lambdas import settings
from entrypoints.lambdas.record_events.handler import record_events
from settleguard_infra.part import PartStack
from settleguard_infra.worker import Queues, Worker, add_function, add_queues, allow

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
        self._start_each_day(self.queues)

    def _start_each_day(self, events: Queues) -> None:
        """Send the message of a new day to the events queue, at 06:00 UTC.

        Not the CDK's `Schedule`, whose role gets more than the right to send.
        """
        name = self.name("daily-message")
        role = iam.Role(
            self,
            "DailyMessageRole",
            role_name=f"{name}-role",
            # Only for this account, so that no schedule of another one can use the role.
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ),
            inline_policies={
                "Send": iam.PolicyDocument(
                    statements=[
                        allow(
                            ["sqs:SendMessage"],
                            events.main.queue_arn,
                            events.dead_letters.queue_arn,
                        )
                    ]
                )
            },
        )
        # The schedule can insert only the full time. The codec takes the date from it.
        message = {"type": "day_started", "day": "<aws.scheduler.scheduled-time>"}
        scheduler.CfnSchedule(
            self,
            "DailyMessage",
            name=name,
            schedule_expression="cron(0 6 * * ? *)",
            schedule_expression_timezone="UTC",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=events.main.queue_arn,
                role_arn=role.role_arn,
                input=json.dumps(message),
                # A message that cannot be sent lands where the dead-letter alarm sees it.
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=events.dead_letters.queue_arn
                ),
            ),
        )
