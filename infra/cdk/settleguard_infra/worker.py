"""What the stacks of the functions share: a queue that feeds a function, and the function."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import aws_cdk as cdk
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from entrypoints.lambdas import batch
from settleguard_infra.part import PartStack

_SRC = Path(__file__).resolve().parents[3] / "src"

# One full CPU.
_MEMORY_MB = 1769
_MAX_RECEIVES = 5

# Not the right to create a log group. With it, log lines that arrive late would bring back a group
# that was deleted with the stack, and the new one would never expire.
WRITE_LOGS = ("logs:CreateLogStream", "logs:PutLogEvents")


@dataclass(frozen=True, slots=True)
class Worker:
    """A function, and how it takes messages from its queue."""

    name: str
    handler: Callable[[batch.SqsEvent, object], batch.BatchResponse]
    timeout_minutes: int
    batch_size: int
    # Set on the event source, so that excess messages wait in the queue. All workers together may
    # have 10, because new AWS accounts can start with no more. The test
    # `test_all_event_sources_together_use_ten_functions_at_most` adds them up.
    max_concurrency: int
    # Lambda takes a waiting close event for a loop, and would stop it after about 16 rounds.
    may_loop: bool = False


class Queues(NamedTuple):
    main: sqs.Queue
    dead_letters: sqs.Queue


def add_queues(stack: PartStack, name: str, worker: Worker, alerts: sns.Topic) -> Queues:
    """The queue that feeds a worker, and its dead-letter queue with an alarm.

    The stack gets their URLs as outputs, `<name>QueueUrl` and `<name>DeadLettersUrl`.
    """
    kind = name.lower()
    dead_letters = sqs.Queue(
        stack,
        f"{name}DeadLetters",
        queue_name=stack.name(f"{kind}-dead-letters"),
        enforce_ssl=True,
        retention_period=cdk.Duration.days(14),
        removal_policy=cdk.RemovalPolicy.DESTROY,
    )
    main = sqs.Queue(
        stack,
        f"{name}Queue",
        queue_name=stack.name(f"{kind}-queue"),
        enforce_ssl=True,
        # Six times the time limit, as AWS advises, so that Lambda can retry a throttled call.
        visibility_timeout=cdk.Duration.minutes(6 * worker.timeout_minutes),
        dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=_MAX_RECEIVES, queue=dead_letters),
        removal_policy=cdk.RemovalPolicy.DESTROY,
    )
    alarm = cloudwatch.Alarm(
        stack,
        f"{name}DeadLettersAlarm",
        alarm_name=stack.name(f"{kind}-alarm"),
        alarm_description=f"SettleGuard set messages from the {kind} queue aside",
        metric=dead_letters.metric_approximate_number_of_messages_visible(
            period=cdk.Duration.minutes(1), statistic="Maximum"
        ),
        threshold=1,
        evaluation_periods=1,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
    )
    alarm.add_alarm_action(cloudwatch_actions.SnsAction(alerts))
    cdk.CfnOutput(stack, f"{name}QueueUrl", value=main.queue_url)
    cdk.CfnOutput(stack, f"{name}DeadLettersUrl", value=dead_letters.queue_url)
    return Queues(main, dead_letters)


def add_function(
    stack: PartStack,
    worker: Worker,
    source: sqs.Queue,
    *,
    environment: Mapping[str, str],
    sends_to: Mapping[str, sqs.IQueue],
    permissions: Sequence[iam.PolicyStatement],
) -> None:
    """A function fed by a queue, with the name of its stack.

    It may send to the queues whose URLs it gets, and to no other.

    The `grant` methods of the CDK are not used, because they allow more than is needed.
    """
    name = stack.stack_name
    log_group = add_log_group(stack, f"{worker.name}Logs", name)
    role = iam.Role(
        stack,
        f"{worker.name}Role",
        role_name=f"{name}-role",
        assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        inline_policies={
            "Work": iam.PolicyDocument(
                statements=[
                    # The ARN of a log group stands for its streams.
                    allow(WRITE_LOGS, log_group.log_group_arn),
                    allow(
                        ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
                        source.queue_arn,
                    ),
                    allow(["sqs:SendMessage"], *(queue.queue_arn for queue in sends_to.values())),
                    *permissions,
                ]
            )
        },
    )
    function = lambda_.Function(
        stack,
        worker.name,
        function_name=name,
        runtime=lambda_.Runtime.PYTHON_3_13,
        architecture=lambda_.Architecture.ARM_64,
        handler=f"{worker.handler.__module__}.{worker.handler.__name__}",
        code=lambda_.Code.from_asset(str(_SRC), exclude=["__pycache__"]),
        memory_size=_MEMORY_MB,
        timeout=cdk.Duration.minutes(worker.timeout_minutes),
        role=role,
        log_group=log_group,
        environment={
            **environment,
            **{variable: queue.queue_url for variable, queue in sends_to.items()},
        },
        recursive_loop=lambda_.RecursiveLoop.ALLOW if worker.may_loop else None,
    )
    lambda_.EventSourceMapping(
        stack,
        f"{worker.name}Source",
        target=function,
        event_source_arn=source.queue_arn,
        batch_size=worker.batch_size,
        max_concurrency=worker.max_concurrency,
        report_batch_item_failures=True,
    )


def add_log_group(scope: Construct, id: str, function_name: str) -> logs.LogGroup:
    """The logs of a function, where Lambda would put them itself."""
    return logs.LogGroup(
        scope,
        id,
        log_group_name=f"/aws/lambda/{function_name}",
        retention=logs.RetentionDays.ONE_WEEK,
        removal_policy=cdk.RemovalPolicy.DESTROY,
    )


def allow(
    actions: Sequence[str], *resources: str, conditions: Mapping[str, Any] | None = None
) -> iam.PolicyStatement:
    return iam.PolicyStatement(
        actions=list(actions), resources=list(resources), conditions=conditions
    )
