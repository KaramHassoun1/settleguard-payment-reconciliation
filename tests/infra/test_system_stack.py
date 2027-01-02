"""The rules that keep the system cheap, safe and easy to remove, checked on its templates."""

from __future__ import annotations

import importlib
import inspect
import json
from collections.abc import Callable
from datetime import date
from fnmatch import fnmatchcase
from graphlib import TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from adapters.dynamodb.table import create_table
from config import settings
from domain.models.events import DayStartedEvent
from domain.models.message_codec import event_from_json
from domain.models.waiting_section import WAITING_DAYS
from entrypoints.aws_check import command as aws_check
from entrypoints.aws_check import stack as deployed_stack
from entrypoints.bench import report as bench_report
from entrypoints.lambdas.post_parts import wiring as post_parts_wiring
from entrypoints.lambdas.record_events import wiring as record_events_wiring
from entrypoints.lambdas.split_files import wiring as split_files_wiring
from tests.infra.synthesized import (
    ALERT_EMAIL,
    SynthesizedStacks,
    arn,
    as_list,
    key,
    names_in,
    ref,
    right_on,
)

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudAssembly
    from mypy_boto3_dynamodb import DynamoDBClient

ROOT = Path(__file__).parents[2]
SRC = ROOT / "src"

# The stack of each function.
STACKS = {
    "split_files": "settleguard-dev-split-files",
    "record_events": "settleguard-dev-record-events",
    "post_parts": "settleguard-dev-post-parts",
}
FUNCTIONS = tuple(STACKS)

# Every name in the system, after `settleguard-<environment>-`. By type, with the property that sets
# the name.
NAMES = {
    ("AWS::CloudWatch::Alarm", "AlarmName"): ["files-alarm", "events-alarm", "parts-alarm"],
    ("AWS::DynamoDB::Table", "TableName"): ["ledger"],
    ("AWS::IAM::Role", "RoleName"): [
        "split-files-role",
        "record-events-role",
        "post-parts-role",
        "empty-inbox-role",
        "daily-message-role",
    ],
    ("AWS::Lambda::Function", "FunctionName"): [
        "split-files",
        "record-events",
        "post-parts",
        "empty-inbox",
    ],
    # CloudFormation adds the account and the Region.
    ("AWS::S3::Bucket", "BucketNamePrefix"): ["inbox"],
    ("AWS::Scheduler::Schedule", "Name"): ["daily-message"],
    ("AWS::SNS::Topic", "TopicName"): ["alerts"],
    ("AWS::SQS::Queue", "QueueName"): [
        "files-queue",
        "events-queue",
        "parts-queue",
        "files-dead-letters",
        "events-dead-letters",
        "parts-dead-letters",
    ],
}
# These cannot be given a name.
NAMELESS = {
    "AWS::Lambda::EventSourceMapping",
    "AWS::S3::BucketPolicy",
    "AWS::SNS::Subscription",
    "AWS::SQS::QueuePolicy",
    # Empties the bucket, so that it can be deleted.
    "Custom::S3AutoDeleteObjects",
}

# What a function uses to receive from its own queue and to send to another.
RECEIVE = {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"}
SEND = {"sqs:SendMessage"}

# The one right to delete: items whose partition key begins like that of the waiting list. A request
# without keys would pass `ForAllValues`, so `Null` asks for them.
ONLY_WAITING_LINES = {
    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["WAITING#*"]},
    "Null": {"dynamodb:LeadingKeys": "false"},
}


def test_the_app_describes_these_stacks_and_no_others(assembly: CloudAssembly) -> None:
    # `stacks` would leave out those in a `cdk.Stage`.
    names = {stack.stack_name for stack in assembly.stacks_recursively}
    assert names == {
        "settleguard-dev-alerts",
        "settleguard-dev-storage",
        *STACKS.values(),
        "settleguard-budget",
    }


def test_a_pattern_of_the_cdk_command_can_name_the_stacks(assembly: CloudAssembly) -> None:
    # It compares a pattern with the ID, which can differ from the name.
    for stack in assembly.stacks_recursively:
        assert stack.hierarchical_id == stack.stack_name


def test_the_data_and_the_alerts_are_apart_from_the_functions(system: SynthesizedStacks) -> None:
    table, _ = system.only("AWS::DynamoDB::Table")
    topic, _ = system.only("AWS::SNS::Topic")
    subscription, _ = system.only("AWS::SNS::Subscription")
    assert system.stacks["settleguard-dev-storage"] == {table}
    assert system.stacks["settleguard-dev-alerts"] == {topic, subscription}


def test_every_resource_is_named_after_its_environment_and_its_purpose(
    system: SynthesizedStacks,
) -> None:
    for (type, property), names in NAMES.items():
        # A resource without the property would get a name from CloudFormation, and fails here.
        found = [properties[property] for properties in system.resources(type).values()]
        assert sorted(found) == sorted(f"settleguard-dev-{name}" for name in names)


def test_a_function_its_role_and_its_queues_have_names_that_belong_together(
    system: SynthesizedStacks,
) -> None:
    queues = system.resources("AWS::SQS::Queue")
    for function, kind in {
        "split_files": "files",
        "record_events": "events",
        "post_parts": "parts",
    }.items():
        _, properties = system.functions()[function]
        name = STACKS[function]
        assert properties["FunctionName"] == name
        role = system.resources("AWS::IAM::Role")[system.role(function)]
        assert role["RoleName"] == f"{name}-role"
        assert queues[system.queue(function)]["QueueName"] == f"settleguard-dev-{kind}-queue"
        dead_letters = queues[system.dead_letters(function)]["QueueName"]
        assert dead_letters == f"settleguard-dev-{kind}-dead-letters"
        [alarm] = [
            alarm["AlarmName"]
            for alarm in system.resources("AWS::CloudWatch::Alarm").values()
            if alarm["Dimensions"][0]["Value"]["Fn::GetAtt"][0] == system.dead_letters(function)
        ]
        assert alarm == f"settleguard-dev-{kind}-alarm"


def test_the_name_of_the_bucket_is_reserved_for_the_account(system: SynthesizedStacks) -> None:
    # Any other name of a bucket is taken as soon as one account in the world has it.
    _, bucket = system.only("AWS::S3::Bucket")
    assert bucket["BucketNamespace"] == "account-regional"
    assert "BucketName" not in bucket


def test_the_system_has_these_types_of_resources_and_no_others(system: SynthesizedStacks) -> None:
    # The other tests look at the types they know, and would not notice a user with an access key.
    types = {resource["Type"] for resource in system.template["Resources"].values()}
    assert types == {type for type, _ in NAMES} | {"AWS::Logs::LogGroup"} | NAMELESS


def test_a_function_is_in_one_stack_with_its_queues_role_logs_and_alarm(
    system: SynthesizedStacks,
) -> None:
    for function, stack in STACKS.items():
        id, properties = system.functions()[function]
        dead_letters = system.dead_letters(function)
        [source] = [
            name
            for name, source in system.resources("AWS::Lambda::EventSourceMapping").items()
            if source["FunctionName"] == ref(id)
        ]
        watched = {"Name": "QueueName", "Value": {"Fn::GetAtt": [dead_letters, "QueueName"]}}
        [alarm] = [
            name
            for name, alarm in system.resources("AWS::CloudWatch::Alarm").items()
            if alarm["Dimensions"] == [watched]
        ]
        assert system.stacks[stack] >= {
            id,
            system.queue(function),
            dead_letters,
            system.role(function),
            properties["LoggingConfig"]["LogGroup"]["Ref"],
            source,
            alarm,
        }


def test_the_inbox_is_in_the_stack_of_the_function_that_reads_it(
    system: SynthesizedStacks,
) -> None:
    bucket, _ = system.only("AWS::S3::Bucket")
    assert bucket in system.stacks[STACKS["split_files"]]


def test_the_cdk_command_asks_before_every_change_and_protects_what_other_stacks_use() -> None:
    options = json.loads((ROOT / "infra/cdk/cdk.json").read_text())
    # It lists the new permissions of a stack, or its other changes if there are none, and asks.
    assert options["requireApproval"] == "any-change"
    # CloudFormation then refuses to delete or replace a table or queue that another stack uses.
    assert options["context"]["@aws-cdk/core:defaultCrossStackReferences"] == "strong"


def test_no_vpc_nat_gateway_or_provisioned_capacity(system: SynthesizedStacks) -> None:
    types = {resource["Type"] for resource in system.template["Resources"].values()}
    assert not [type for type in types if type.startswith("AWS::EC2::")]
    assert {
        "VpcConfig",
        "ProvisionedThroughput",
        "ProvisionedConcurrencyConfig",
        "ProvisionedPollerConfig",
    }.isdisjoint(names_in(system.template))
    _, table = system.only("AWS::DynamoDB::Table")
    assert table["BillingMode"] == "PAY_PER_REQUEST"


class AskedForATable:
    """Stands in for DynamoDB, and keeps the request for a table."""

    def __init__(self) -> None:
        self.request: dict[str, Any] = {}

    def create_table(self, **request: Any) -> None:
        self.request = request

    def get_waiter(self, _: str) -> Any:
        return self

    def wait(self, **_: Any) -> None: ...


def test_the_table_has_the_keys_of_the_adapters(system: SynthesizedStacks) -> None:
    """And the same index. The CDK may not import the adapters, so both name them."""
    _, table = system.only("AWS::DynamoDB::Table")
    asked = AskedForATable()
    create_table(cast("DynamoDBClient", asked), "any")
    for property in ("KeySchema", "AttributeDefinitions", "GlobalSecondaryIndexes"):
        assert table[property] == asked.request[property]


def test_the_index_holds_only_keys(system: SynthesizedStacks) -> None:
    # Each write of an entry is paid for by its size, and an exception can have 300 KB.
    _, table = system.only("AWS::DynamoDB::Table")
    [index] = table["GlobalSecondaryIndexes"]
    assert index["Projection"] == {"ProjectionType": "KEYS_ONLY"}


def test_every_queue_has_a_dead_letter_queue_that_keeps_messages_for_14_days(
    system: SynthesizedStacks,
) -> None:
    queues = system.resources("AWS::SQS::Queue")
    feeding = {system.queue(function) for function in FUNCTIONS}
    dead_letters = {system.dead_letters(function) for function in FUNCTIONS}
    assert len(feeding) == len(dead_letters) == 3
    assert set(queues) == feeding | dead_letters

    for id in feeding:
        assert queues[id]["RedrivePolicy"]["maxReceiveCount"] == 5
    for id in dead_letters:
        assert "RedrivePolicy" not in queues[id]
        assert queues[id]["MessageRetentionPeriod"] == 14 * 24 * 60 * 60
    assert "FifoQueue" not in names_in(queues)


def test_every_dead_letter_queue_has_an_alarm_that_sends_an_email(
    system: SynthesizedStacks,
) -> None:
    topic, _ = system.only("AWS::SNS::Topic")
    _, subscription = system.only("AWS::SNS::Subscription")
    assert subscription == {"Protocol": "email", "Endpoint": ALERT_EMAIL, "TopicArn": ref(topic)}

    alarms = system.resources("AWS::CloudWatch::Alarm").values()
    watched = [alarm["Dimensions"] for alarm in alarms]
    expected = [
        [{"Name": "QueueName", "Value": {"Fn::GetAtt": [system.dead_letters(f), "QueueName"]}}]
        for f in FUNCTIONS
    ]
    assert sorted(watched, key=key) == sorted(expected, key=key)
    for alarm in alarms:
        assert (alarm["Namespace"], alarm["MetricName"]) == (
            "AWS/SQS",
            "ApproximateNumberOfMessagesVisible",
        )
        assert (alarm["Statistic"], alarm["Period"], alarm["EvaluationPeriods"]) == (
            "Maximum",
            60,
            1,
        )
        assert alarm["Threshold"] == 1
        assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert alarm["TreatMissingData"] == "notBreaching"
        assert alarm["AlarmActions"] == [ref(topic)]
        # One email when it starts, and nothing when it ends.
        assert "OKActions" not in alarm
        assert "InsufficientDataActions" not in alarm


def test_a_message_stays_hidden_for_six_times_the_time_limit(system: SynthesizedStacks) -> None:
    queues = system.resources("AWS::SQS::Queue")
    for function in FUNCTIONS:
        _, properties = system.functions()[function]
        visibility = queues[system.queue(function)]["VisibilityTimeout"]
        assert visibility == 6 * properties["Timeout"]


def test_every_event_source_reports_failures_per_message(system: SynthesizedStacks) -> None:
    for source in system.resources("AWS::Lambda::EventSourceMapping").values():
        assert source["FunctionResponseTypes"] == ["ReportBatchItemFailures"]


def test_all_event_sources_together_use_ten_functions_at_most(system: SynthesizedStacks) -> None:
    sources = system.resources("AWS::Lambda::EventSourceMapping").values()
    # A source without a limit has no such property, and fails here.
    assert sum(source["ScalingConfig"]["MaximumConcurrency"] for source in sources) <= 10


def test_functions_have_the_settings_of_the_design(system: SynthesizedStacks) -> None:
    functions = system.functions()
    assert set(functions) == set(FUNCTIONS)
    settings = {}
    for name, (_, function) in functions.items():
        assert function["Runtime"] == "python3.13"
        assert function["Architectures"] == ["arm64"]
        assert function["MemorySize"] == 1769
        source = system.event_source(name)
        concurrency = source["ScalingConfig"]["MaximumConcurrency"]
        settings[name] = (source["BatchSize"], concurrency, function["Timeout"])
    assert settings == {
        "split_files": (1, 2, 300),
        "record_events": (10, 5, 60),
        "post_parts": (1, 3, 300),
    }


def test_the_benchmark_compares_with_the_time_limits_of_the_functions(
    system: SynthesizedStacks,
) -> None:
    limits = {name: function["Timeout"] for name, (_, function) in system.functions().items()}
    assert limits["record_events"] == bench_report.RECORD_EVENTS_TIMEOUT_SECONDS
    assert limits["post_parts"] == bench_report.POST_PARTS_TIMEOUT_SECONDS


def test_every_event_source_has_these_settings_and_no_others(system: SynthesizedStacks) -> None:
    # A filter would delete messages unseen, and a disabled source would never take any.
    for source in system.resources("AWS::Lambda::EventSourceMapping").values():
        assert set(source) == {
            "BatchSize",
            "EventSourceArn",
            "FunctionName",
            "FunctionResponseTypes",
            "ScalingConfig",
            "Tags",
        }


def test_only_record_events_may_run_in_a_loop(system: SynthesizedStacks) -> None:
    allowed = {
        id
        for id, function in system.resources("AWS::Lambda::Function").items()
        if function.get("RecursiveLoop", "Terminate") != "Terminate"
    }
    record_events, _ = system.functions()["record_events"]
    assert allowed == {record_events}


def test_every_function_including_helpers_logs_to_a_group_in_the_stack(
    system: SynthesizedStacks,
) -> None:
    groups = system.resources("AWS::Logs::LogGroup")
    for group in groups.values():
        assert group["RetentionInDays"] == 7

    functions = system.resources("AWS::Lambda::Function").values()
    # The CDK's function that empties the bucket is the fourth.
    assert len(functions) == 4
    used = [function["LoggingConfig"]["LogGroup"] for function in functions]
    assert sorted(used, key=key) == sorted(map(ref, groups), key=key)
    for function in functions:
        # Where Lambda, its console and the check for leftovers look for the logs of a function.
        group = groups[function["LoggingConfig"]["LogGroup"]["Ref"]]
        assert group["LogGroupName"] == f"/aws/lambda/{function['FunctionName']}"


def test_no_role_can_create_a_log_group(system: SynthesizedStacks) -> None:
    """Late log lines would bring back a group that was just deleted, without an expiry."""
    roles = system.resources("AWS::IAM::Role")
    for id, role in roles.items():
        assert "ManagedPolicyArns" not in role, f"{id} has the rights of a managed policy"
        actions = [a for s in system.statements(id) for a in as_list(s["Action"])]
        assert actions
        assert not [a for a in actions if fnmatchcase("logs:createloggroup", a.lower())]

    # The helper that empties the bucket always runs just before its log group is deleted.
    [helper] = [
        function
        for function in system.resources("AWS::Lambda::Function").values()
        if function["Runtime"].startswith("nodejs")
    ]
    others = {system.role(function) for function in FUNCTIONS} | {schedule_role(system)}
    [helper_role] = set(roles) - others
    assert helper["Role"] == arn(helper_role)
    logs = arn(helper["LoggingConfig"]["LogGroup"]["Ref"])
    assert system.allowed(helper_role) == {key(logs): {"logs:CreateLogStream", "logs:PutLogEvents"}}


def test_log_groups_are_deleted_after_what_writes_to_them(system: SynthesizedStacks) -> None:
    dependencies = system.dependencies()
    for id, function in system.resources("AWS::Lambda::Function").items():
        group = function["LoggingConfig"]["LogGroup"]["Ref"]
        role = function["Role"]["Fn::GetAtt"][0]
        assert group in dependencies[id]
        assert group in dependencies[role]


def test_no_resources_wait_for_each_other(system: SynthesizedStacks) -> None:
    # CloudFormation would refuse them, but only when the stack is deployed. Raises CycleError.
    TopologicalSorter(system.dependencies()).prepare()


def test_nothing_is_kept_when_the_stack_is_deleted(system: SynthesizedStacks) -> None:
    resources = system.template["Resources"]
    assert resources
    for id, resource in resources.items():
        for policy in ("DeletionPolicy", "UpdateReplacePolicy"):
            assert resource.get(policy, "Delete") == "Delete", f"{id} outlives the stack"
    assert "DeletionProtectionEnabled" not in names_in(resources)
    assert not any(stack.termination_protection for stack in system.artifacts.values())

    # A bucket with files in it cannot be deleted, so a helper empties it first.
    bucket, _ = system.only("AWS::S3::Bucket")
    _, emptied = system.only("Custom::S3AutoDeleteObjects")
    assert emptied["BucketName"] == ref(bucket)


def test_the_bucket_is_private_and_connections_without_tls_are_refused(
    system: SynthesizedStacks,
) -> None:
    bucket, properties = system.only("AWS::S3::Bucket")
    assert properties["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }
    _, bucket_policy = system.only("AWS::S3::BucketPolicy")
    assert bucket_policy["Bucket"] == ref(bucket)
    [refusal] = refusals_without_tls(bucket_policy)
    assert refusal["Action"] == "s3:*"
    assert refusal["Resource"] == [arn(bucket), {"Fn::Join": ["", [arn(bucket), "/*"]]}]

    queues = system.resources("AWS::SQS::Queue")
    assert len(queues) == 6
    refusing = []
    for policy in system.resources("AWS::SQS::QueuePolicy").values():
        [queue] = policy["Queues"]
        [refusal] = refusals_without_tls(policy)
        assert refusal["Action"] == "sqs:*"
        assert refusal["Resource"] == arn(queue["Ref"])
        refusing.append(queue["Ref"])
    assert sorted(refusing) == sorted(queues)


def refusals_without_tls(policy: Any) -> list[Any]:
    """The statements that refuse everyone who connects without TLS."""
    return [
        statement
        for statement in policy["PolicyDocument"]["Statement"]
        if statement["Effect"] == "Deny"
        and statement["Principal"] == {"AWS": "*"}
        and statement["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    ]


def test_encryption_is_the_free_default(system: SynthesizedStacks) -> None:
    names = set(names_in(system.template["Resources"]))
    # Keys of our own cost money, and the default can be switched off for a queue.
    assert names.isdisjoint({"KmsMasterKeyId", "KMSMasterKeyID", "KmsKeyId", "SSESpecification"})
    assert "SqsManagedSseEnabled" not in names


def test_new_files_in_the_inbox_are_announced_on_the_files_queue(system: SynthesizedStacks) -> None:
    files = system.queue("split_files")
    bucket, properties = system.only("AWS::S3::Bucket")
    assert properties["NotificationConfiguration"] == {
        "QueueConfigurations": [
            {
                "Event": "s3:ObjectCreated:*",
                "Filter": {
                    "S3Key": {
                        "Rules": [
                            {"Name": "prefix", "Value": "inbox/"},
                            {"Name": "suffix", "Value": ".jsonl"},
                        ]
                    }
                },
                "Queue": arn(files),
            }
        ]
    }

    policies = system.resources("AWS::SQS::QueuePolicy")
    [policy] = [id for id, properties in policies.items() if properties["Queues"] == [ref(files)]]
    # S3 tries the queue when the bucket is made, so the permission has to be there by then.
    assert policy in system.template["Resources"][bucket]["DependsOn"]
    senders = {
        id: [s for s in properties["PolicyDocument"]["Statement"] if s["Effect"] == "Allow"]
        for id, properties in policies.items()
    }
    assert senders.pop(policy) == [
        {
            "Effect": "Allow",
            "Principal": {"Service": "s3.amazonaws.com"},
            "Action": "sqs:SendMessage",
            "Resource": arn(files),
            "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}},
        }
    ]
    assert not any(senders.values())


def test_no_role_of_ours_has_a_wildcard_action(system: SynthesizedStacks) -> None:
    for function in FUNCTIONS:
        statements = system.statements(system.role(function))
        assert statements
        for statement in statements:
            assert "NotAction" not in statement
            assert "NotResource" not in statement
            assert not [action for action in as_list(statement["Action"]) if "*" in action]


def test_each_role_allows_what_its_function_needs_and_nothing_else(
    system: SynthesizedStacks,
) -> None:
    """Resources are compared as well, so the only wildcards are those written out here.

    The ARN of a log group stands for its streams: CloudFormation ends it with `:*`.
    """
    bucket, _ = system.only("AWS::S3::Bucket")
    table, _ = system.only("AWS::DynamoDB::Table")
    events, events_dead_letters = (
        system.queue("record_events"),
        system.dead_letters("record_events"),
    )
    parts, parts_dead_letters = system.queue("post_parts"), system.dead_letters("post_parts")
    expected: dict[str, list[tuple[Any, set[str]]]] = {
        "split_files": [
            ({"Fn::Join": ["", [arn(bucket), "/inbox/*"]]}, {"s3:GetObject"}),
            (arn(system.queue("split_files")), RECEIVE),
            (arn(events), SEND),
            (arn(events_dead_letters), SEND),
        ],
        "record_events": [
            (
                arn(table),
                {
                    "dynamodb:GetItem",
                    "dynamodb:Query",
                    "dynamodb:PutItem",
                    "dynamodb:ConditionCheckItem",
                },
            ),
            # It sends a close event that has to wait to its own queue.
            (arn(events), RECEIVE | SEND),
            (arn(parts), SEND),
            (arn(events_dead_letters), SEND),
        ],
        "post_parts": [
            (
                arn(table),
                {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"},
            ),
            (arn(parts), RECEIVE),
            (arn(parts_dead_letters), SEND),
        ],
    }
    delete_waiting_lines = right_on(arn(table), ONLY_WAITING_LINES)
    # The loop would pass over a function that is not written out here.
    assert set(expected) == set(FUNCTIONS)
    for function, rights in expected.items():
        _, properties = system.functions()[function]
        logs = arn(properties["LoggingConfig"]["LogGroup"]["Ref"])
        rights.append((logs, {"logs:CreateLogStream", "logs:PutLogEvents"}))
        allowed = system.allowed(system.role(function))
        expected_of_it = {key(resource): may for resource, may in rights}
        if function == "post_parts":
            expected_of_it[delete_waiting_lines] = {"dynamodb:DeleteItem"}
        assert allowed == expected_of_it


def test_each_function_has_its_own_role_without_managed_policies(system: SynthesizedStacks) -> None:
    roles = system.resources("AWS::IAM::Role")
    used = {system.role(function) for function in FUNCTIONS}
    assert len(used) == len(FUNCTIONS)
    for role in used:
        assert "ManagedPolicyArns" not in roles[role]
        [trust] = roles[role]["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "lambda.amazonaws.com"}


def test_no_role_but_that_of_post_parts_can_delete_an_item(system: SynthesizedStacks) -> None:
    deletes = ("dynamodb:deleteitem", "dynamodb:batchwriteitem", "dynamodb:partiqldelete")
    found = [
        (role, statement)
        for role in system.resources("AWS::IAM::Role")
        for statement in system.statements(role)
        for action in as_list(statement["Action"])
        # As IAM reads an action: without regard to case, and with `*` for any text.
        if any(fnmatchcase(delete, action.lower()) for delete in deletes)
    ]
    [(role, statement)] = found
    assert role == system.role("post_parts")
    assert statement["Action"] == "dynamodb:DeleteItem"
    assert statement["Condition"] == ONLY_WAITING_LINES


def test_the_table_has_no_policy_of_its_own(system: SynthesizedStacks) -> None:
    """A resource policy could allow a delete that no role has, past every test of the roles."""
    _, table = system.only("AWS::DynamoDB::Table")
    assert "ResourcePolicy" not in table


def schedule_role(system: SynthesizedStacks) -> str:
    """The logical ID of the role that the schedule sends with."""
    _, schedule = system.only("AWS::Scheduler::Schedule")
    id, attribute = schedule["Target"]["RoleArn"]["Fn::GetAtt"]
    assert attribute == "Arn"
    return str(id)


def test_the_day_message_is_sent_to_the_events_queue_at_6_utc(system: SynthesizedStacks) -> None:
    _, schedule = system.only("AWS::Scheduler::Schedule")
    # A copy, because the template is shared between the tests.
    target = dict(schedule["Target"])
    assert json.loads(target.pop("Input")) == {
        "type": "day_started",
        "day": "<aws.scheduler.scheduled-time>",
    }
    # Written out, so that the schedule is on: without a state it is.
    assert schedule | {"Target": target} == {
        "Name": "settleguard-dev-daily-message",
        "ScheduleExpression": "cron(0 6 * * ? *)",
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": {
            "Arn": arn(system.queue("record_events")),
            "RoleArn": arn(schedule_role(system)),
            "DeadLetterConfig": {"Arn": arn(system.dead_letters("record_events"))},
        },
    }


def test_the_day_message_is_read_as_the_day_it_was_sent(system: SynthesizedStacks) -> None:
    _, schedule = system.only("AWS::Scheduler::Schedule")
    # As EventBridge Scheduler fills it in.
    body = schedule["Target"]["Input"].replace(
        "<aws.scheduler.scheduled-time>", "2027-01-08T06:00:00Z"
    )
    assert event_from_json(body) == DayStartedEvent(date(2027, 1, 8))


def test_the_schedule_may_send_to_the_two_queues_and_do_nothing_else(
    system: SynthesizedStacks,
) -> None:
    id = schedule_role(system)
    role = system.resources("AWS::IAM::Role")[id]
    assert role["RoleName"] == "settleguard-dev-daily-message-role"
    assert "ManagedPolicyArns" not in role
    assert role["AssumeRolePolicyDocument"]["Statement"] == [
        {
            "Effect": "Allow",
            "Principal": {"Service": "scheduler.amazonaws.com"},
            "Action": "sts:AssumeRole",
            # Not for a schedule of another account, which could name this role.
            "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}},
        }
    ]
    events, dead_letters = system.queue("record_events"), system.dead_letters("record_events")
    assert system.allowed(id) == {key(arn(events)): SEND, key(arn(dead_letters)): SEND}
    for statement in system.statements(id):
        assert set(statement) == {"Effect", "Action", "Resource"}


def test_the_schedule_is_in_the_stack_of_the_queue_it_writes_to(
    system: SynthesizedStacks,
) -> None:
    schedule, _ = system.only("AWS::Scheduler::Schedule")
    assert system.stacks[STACKS["record_events"]] >= {schedule, schedule_role(system)}


@pytest.mark.parametrize(
    ("function", "wiring"),
    [
        ("split_files", split_files_wiring.build_file_splitting_service),
        ("record_events", record_events_wiring.build_event_delivery_service),
        ("post_parts", post_parts_wiring.build_window_part_delivery_service),
    ],
    ids=FUNCTIONS,
)
def test_functions_get_the_environment_the_handlers_read(
    system: SynthesizedStacks,
    aws: None,
    monkeypatch: pytest.MonkeyPatch,
    function: str,
    wiring: Any,
) -> None:
    bucket, _ = system.only("AWS::S3::Bucket")
    table, _ = system.only("AWS::DynamoDB::Table")
    # The URL of a queue is what a reference to it gives.
    resources = {
        settings.INBOX_BUCKET: ref(bucket),
        settings.TABLE_NAME: ref(table),
        settings.EVENTS_QUEUE_URL: ref(system.queue("record_events")),
        settings.EVENTS_DEAD_LETTERS_URL: ref(system.dead_letters("record_events")),
        settings.PARTS_QUEUE_URL: ref(system.queue("post_parts")),
        settings.PARTS_DEAD_LETTERS_URL: ref(system.dead_letters("post_parts")),
        settings.WAITING_DAYS: str(WAITING_DAYS),
    }
    read = []

    def read_setting(name: str) -> str:
        read.append(name)
        # The one setting that is not a name, so the function has to be able to read it.
        return str(resources[name]) if name == settings.WAITING_DAYS else "set"

    monkeypatch.setattr(settings, "read_setting", read_setting)
    # Past the cache, which would keep this use case for the tests that follow.
    build: Callable[[], object] = wiring.__wrapped__
    build()

    _, properties = system.functions()[function]
    assert properties["Environment"] == {"Variables": {name: resources[name] for name in read}}


def test_every_handler_name_is_a_real_function(system: SynthesizedStacks) -> None:
    for name, (_, properties) in system.functions().items():
        assert properties["Handler"] == f"entrypoints.lambdas.{name}.{name}.{name}"
        module, _, attribute = properties["Handler"].rpartition(".")
        assert inspect.isfunction(getattr(importlib.import_module(module), attribute))


def test_the_code_of_the_functions_is_the_src_folder(system: SynthesizedStacks) -> None:
    expected = {path.relative_to(SRC) for path in SRC.rglob("*.py")}
    for _, properties in system.functions().values():
        # The CDK uploads the folder `asset.<hash>` as the object `<hash>.zip`.
        package = system.directory / f"asset.{properties['Code']['S3Key'].removesuffix('.zip')}"
        packaged = {path.relative_to(package) for path in package.rglob("*") if path.is_file()}
        assert not [path for path in packaged if "__pycache__" in path.parts]
        assert expected <= packaged


def test_the_outputs_name_the_inbox_the_table_and_the_queues(system: SynthesizedStacks) -> None:
    bucket, _ = system.only("AWS::S3::Bucket")
    table, _ = system.only("AWS::DynamoDB::Table")
    outputs = {name: output["Value"] for name, output in system.template["Outputs"].items()}
    assert outputs == {
        "InboxName": ref(bucket),
        "TableName": ref(table),
        "FilesQueueUrl": ref(system.queue("split_files")),
        "EventsQueueUrl": ref(system.queue("record_events")),
        "PartsQueueUrl": ref(system.queue("post_parts")),
        "FilesDeadLettersUrl": ref(system.dead_letters("split_files")),
        "EventsDeadLettersUrl": ref(system.dead_letters("record_events")),
        "PartsDeadLettersUrl": ref(system.dead_letters("post_parts")),
    }


def test_the_aws_check_reads_every_stack_and_finds_its_outputs_there(
    system: SynthesizedStacks,
) -> None:
    environment = aws_check.DEFAULT_ENVIRONMENT
    needed = {
        deployed_stack.stack_name(part, environment): set(outputs)
        for part, outputs in deployed_stack.OUTPUTS.items()
    }
    # A stack that is left out here would not be found if it is left over.
    assert set(needed) == set(system.stacks)
    for name, outputs in needed.items():
        assert outputs <= set(system.artifacts[name].template.get("Outputs", {}))
    assert set(deployed_stack.DEAD_LETTER_OUTPUTS) <= set().union(*needed.values())


def test_the_aws_check_looks_at_every_dead_letter_queue(system: SynthesizedStacks) -> None:
    # It would report that there are no dead letters without having looked at a queue left out here.
    outputs = system.template["Outputs"]
    watched = [outputs[name]["Value"] for name in deployed_stack.DEAD_LETTER_OUTPUTS]
    expected = [ref(system.dead_letters(function)) for function in FUNCTIONS]
    assert sorted(watched, key=key) == sorted(expected, key=key)


def test_every_stack_has_the_tags_that_the_aws_check_looks_for(system: SynthesizedStacks) -> None:
    # CloudFormation passes the tags of a stack on to its resources.
    for stack in system.artifacts.values():
        assert stack.tags == {
            deployed_stack.PROJECT_TAG: deployed_stack.PROJECT,
            deployed_stack.ENVIRONMENT_TAG: aws_check.DEFAULT_ENVIRONMENT,
        }


def test_the_stacks_fit_any_account_and_region(system: SynthesizedStacks) -> None:
    for stack in system.artifacts.values():
        environment = stack.environment
        assert (environment.account, environment.region) == ("unknown-account", "unknown-region")
    # What has to be looked up in an account is listed as missing.
    assert "missing" not in json.loads((system.directory / "manifest.json").read_text())
