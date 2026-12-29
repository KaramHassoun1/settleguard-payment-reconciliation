"""The system on AWS: an inbox in S3, three queues with a function behind each, and one table.

Nothing in it bills by the hour, and deleting the stack leaves nothing behind.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, cast

import aws_cdk as cdk
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from entrypoints.lambdas import batch, settings
from entrypoints.lambdas.post_parts import handler as post_parts
from entrypoints.lambdas.record_events import handler as record_events
from entrypoints.lambdas.split_files import handler as split_files

_SRC = Path(__file__).resolve().parents[3] / "src"

# One full CPU.
_MEMORY_MB = 1769
_MAX_RECEIVES = 5

# Not the right to create a log group. With it, log lines that arrive late would bring back a group
# that was deleted with the stack, and the new one would never expire.
_WRITE_LOGS = ("logs:CreateLogStream", "logs:PutLogEvents")


@dataclass(frozen=True, slots=True)
class _Worker:
    """A function, and how it takes messages from its queue."""

    name: str
    handler: Callable[[batch.SqsEvent, object], batch.BatchResponse]
    timeout_minutes: int
    batch_size: int
    # Set on the event source, so that excess messages wait in the queue. The three add up to 10,
    # because new AWS accounts can start with no more.
    max_concurrency: int
    # Lambda takes a waiting close event for a loop, and would stop it after about 16 rounds.
    may_loop: bool = False


_SPLIT_FILES = _Worker(
    "SplitFiles", split_files.split_files, timeout_minutes=5, batch_size=1, max_concurrency=2
)
_RECORD_EVENTS = _Worker(
    "RecordEvents",
    record_events.record_events,
    timeout_minutes=1,
    batch_size=10,
    max_concurrency=5,
    may_loop=True,
)
_POST_PARTS = _Worker(
    "PostParts", post_parts.post_parts, timeout_minutes=5, batch_size=1, max_concurrency=3
)


class _Queues(NamedTuple):
    main: sqs.Queue
    dead_letters: sqs.Queue


class SystemStack(cdk.Stack):
    def __init__(self, scope: Construct, id: str, *, alert_email: str) -> None:
        super().__init__(scope, id)
        cdk.Tags.of(self).add("project", "settleguard")

        alerts = sns.Topic(self, "Alerts")
        alerts.add_subscription(subscriptions.EmailSubscription(alert_email))
        table = dynamodb.Table(
            self,
            "Table",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        files = self._queues("Files", _SPLIT_FILES, alerts)
        events = self._queues("Events", _RECORD_EVENTS, alerts)
        parts = self._queues("Parts", _POST_PARTS, alerts)
        inbox = self._inbox(files.main)

        self._function(
            _SPLIT_FILES,
            files.main,
            settings={settings.INBOX_BUCKET: inbox.bucket_name},
            sends_to={
                settings.EVENTS_QUEUE_URL: events.main,
                settings.EVENTS_DEAD_LETTERS_URL: events.dead_letters,
            },
            # Not `grant_read`, which also allows to list the bucket and adds wildcards.
            permissions=[_allow(["s3:GetObject"], inbox.arn_for_objects("inbox/*"))],
        )
        self._function(
            _RECORD_EVENTS,
            events.main,
            settings={settings.TABLE_NAME: table.table_name},
            sends_to={
                settings.EVENTS_QUEUE_URL: events.main,
                settings.PARTS_QUEUE_URL: parts.main,
                settings.EVENTS_DEAD_LETTERS_URL: events.dead_letters,
            },
            permissions=[
                _allow(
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
        self._function(
            _POST_PARTS,
            parts.main,
            settings={settings.TABLE_NAME: table.table_name},
            sends_to={settings.PARTS_DEAD_LETTERS_URL: parts.dead_letters},
            permissions=[
                _allow(
                    [
                        "dynamodb:GetItem",
                        "dynamodb:Query",
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                    ],
                    table.table_arn,
                )
            ],
        )

        outputs = {
            "InboxName": inbox.bucket_name,
            "TableName": table.table_name,
            "FilesDeadLettersUrl": files.dead_letters.queue_url,
            "EventsDeadLettersUrl": events.dead_letters.queue_url,
            "PartsDeadLettersUrl": parts.dead_letters.queue_url,
            "EventsQueueUrl": events.main.queue_url,
            "PartsQueueUrl": parts.main.queue_url,
        }
        for name, value in outputs.items():
            cdk.CfnOutput(self, name, value=value)

    def _queues(self, name: str, worker: _Worker, alerts: sns.Topic) -> _Queues:
        """The queue that feeds a worker, and its dead-letter queue with an alarm."""
        dead_letters = sqs.Queue(
            self,
            f"{name}DeadLetters",
            enforce_ssl=True,
            retention_period=cdk.Duration.days(14),
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        main = sqs.Queue(
            self,
            f"{name}Queue",
            enforce_ssl=True,
            # Six times the time limit, as AWS advises, so that Lambda can retry a throttled call.
            visibility_timeout=cdk.Duration.minutes(6 * worker.timeout_minutes),
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=_MAX_RECEIVES, queue=dead_letters
            ),
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        alarm = cloudwatch.Alarm(
            self,
            f"{name}DeadLettersAlarm",
            alarm_description=f"SettleGuard set messages from the {name.lower()} queue aside",
            metric=dead_letters.metric_approximate_number_of_messages_visible(
                period=cdk.Duration.minutes(1), statistic="Maximum"
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alarm.add_alarm_action(cloudwatch_actions.SnsAction(alerts))
        return _Queues(main, dead_letters)

    def _inbox(self, files: sqs.Queue) -> s3.Bucket:
        """The bucket for files, which announces the new ones on a queue."""
        inbox = s3.Bucket(
            self,
            "Inbox",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            auto_delete_objects=True,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        self._tie_helper_logs_to_the_stack()

        permission = files.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ServicePrincipal("s3.amazonaws.com")],
                actions=["sqs:SendMessage"],
                resources=[files.queue_arn],
                # Not the ARN of the bucket: bucket and policy would then wait for each other.
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            )
        )
        # Not `add_event_notification`, which adds a helper function whose logs outlive the stack.
        bucket = cast(s3.CfnBucket, inbox.node.default_child)
        bucket.notification_configuration = s3.CfnBucket.NotificationConfigurationProperty(
            queue_configurations=[
                s3.CfnBucket.QueueConfigurationProperty(
                    event="s3:ObjectCreated:*",
                    queue=files.queue_arn,
                    filter=s3.CfnBucket.NotificationFilterProperty(
                        s3_key=s3.CfnBucket.S3KeyFilterProperty(
                            rules=[
                                s3.CfnBucket.FilterRuleProperty(name="prefix", value="inbox/"),
                                s3.CfnBucket.FilterRuleProperty(name="suffix", value=".jsonl"),
                            ]
                        )
                    ),
                )
            ]
        )
        # S3 sends a test message when the bucket is made, and fails if it may not.
        if permission.policy_dependable is not None:
            bucket.node.add_dependency(permission.policy_dependable)
        return inbox

    def _tie_helper_logs_to_the_stack(self) -> None:
        """Let the CDK's function that empties the bucket log to a group in the stack and no other.

        By default it has no group in the stack, and its role may create one. Its rights on the
        bucket are not in the role but in the policy of the bucket, so they stay.
        """
        helper_logs = self._log_group("EmptyInboxLogs")
        provider = self.node.find_child("Custom::S3AutoDeleteObjectsCustomResourceProvider")
        handler = cast(cdk.CfnResource, provider.node.find_child("Handler"))
        handler.add_property_override("LoggingConfig", {"LogGroup": helper_logs.log_group_name})
        role = cast(cdk.CfnResource, provider.node.find_child("Role"))
        role.add_property_deletion_override("ManagedPolicyArns")
        write_logs = iam.PolicyDocument(statements=[_allow(_WRITE_LOGS, helper_logs.log_group_arn)])
        role.add_property_override(
            "Policies", [{"PolicyName": "WriteLogs", "PolicyDocument": write_logs.to_json()}]
        )

    def _function(
        self,
        worker: _Worker,
        source: sqs.Queue,
        *,
        settings: Mapping[str, str],
        sends_to: Mapping[str, sqs.Queue],
        permissions: Sequence[iam.PolicyStatement],
    ) -> None:
        """A function fed by a queue. It may send to the queues whose URLs it gets, and no other.

        The `grant` methods of the CDK are not used, because they allow more than is needed.
        """
        log_group = self._log_group(f"{worker.name}Logs")
        role = iam.Role(
            self,
            f"{worker.name}Role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            inline_policies={
                "Work": iam.PolicyDocument(
                    statements=[
                        # The ARN of a log group stands for its streams.
                        _allow(_WRITE_LOGS, log_group.log_group_arn),
                        _allow(
                            ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
                            source.queue_arn,
                        ),
                        _allow(
                            ["sqs:SendMessage"], *(queue.queue_arn for queue in sends_to.values())
                        ),
                        *permissions,
                    ]
                )
            },
        )
        function = lambda_.Function(
            self,
            worker.name,
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler=f"{worker.handler.__module__}.{worker.handler.__name__}",
            code=lambda_.Code.from_asset(str(_SRC), exclude=["__pycache__"]),
            memory_size=_MEMORY_MB,
            timeout=cdk.Duration.minutes(worker.timeout_minutes),
            role=role,
            log_group=log_group,
            environment={
                **settings,
                **{variable: queue.queue_url for variable, queue in sends_to.items()},
            },
            recursive_loop=lambda_.RecursiveLoop.ALLOW if worker.may_loop else None,
        )
        lambda_.EventSourceMapping(
            self,
            f"{worker.name}Source",
            target=function,
            event_source_arn=source.queue_arn,
            batch_size=worker.batch_size,
            max_concurrency=worker.max_concurrency,
            report_batch_item_failures=True,
        )

    def _log_group(self, name: str) -> logs.LogGroup:
        return logs.LogGroup(
            self,
            name,
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )


def _allow(actions: Sequence[str], *resources: str) -> iam.PolicyStatement:
    return iam.PolicyStatement(actions=list(actions), resources=list(resources))
