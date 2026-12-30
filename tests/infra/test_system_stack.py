"""The rules that keep the stack cheap, safe and easy to remove, checked on its template."""

from __future__ import annotations

import importlib
import inspect
import json
from collections.abc import Callable
from fnmatch import fnmatchcase
from graphlib import TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from entrypoints.aws_check import stack as deployed_stack
from entrypoints.bench import report as bench_report
from entrypoints.lambdas import settings
from entrypoints.lambdas.post_parts import wiring as post_parts_wiring
from entrypoints.lambdas.record_events import wiring as record_events_wiring
from entrypoints.lambdas.split_files import wiring as split_files_wiring
from tests.infra.synthesized import (
    ALERT_EMAIL,
    SUB_STACK,
    SynthesizedStack,
    arn,
    as_list,
    dependencies_in,
    key,
    names_in,
    ref,
    sub_stacks_in,
)

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudAssembly

ROOT = Path(__file__).parents[2]
SRC = ROOT / "src"

# The sub-stack of each function.
SUB_STACKS = {
    "split_files": "SplitFiles",
    "record_events": "RecordEvents",
    "post_parts": "PostParts",
}
FUNCTIONS = tuple(SUB_STACKS)

# What a function uses to receive from its own queue and to send to another.
RECEIVE = {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"}
SEND = {"sqs:SendMessage"}


def test_the_app_describes_no_stack_that_the_tests_do_not_read(assembly: CloudAssembly) -> None:
    # A sub-stack written as `cdk.Stack` and not `cdk.NestedStack` becomes a stack of its own, and
    # nothing here would look into it. `stacks` would leave out those in a `cdk.Stage`.
    names = {stack.stack_name for stack in assembly.stacks_recursively}
    assert names == {"SettleGuard", "SettleGuardBudget"}


def test_the_data_and_each_function_have_a_sub_stack(system: SynthesizedStack) -> None:
    assert set(system.sub_stacks) == {"Storage", *SUB_STACKS.values()}
    table, _ = system.only("AWS::DynamoDB::Table")
    assert system.sub_stacks["Storage"] == {table}
    types = {resource["Type"] for resource in system.parent["Resources"].values()}
    assert types == {"AWS::SNS::Topic", "AWS::SNS::Subscription", SUB_STACK}


def test_the_system_has_these_types_of_resources_and_no_others(system: SynthesizedStack) -> None:
    # The other tests look at the types they know, and would not notice a user with an access key.
    types = {resource["Type"] for resource in system.template["Resources"].values()}
    assert types == {
        "AWS::CloudWatch::Alarm",
        "AWS::DynamoDB::Table",
        "AWS::IAM::Role",
        "AWS::Lambda::EventSourceMapping",
        "AWS::Lambda::Function",
        "AWS::Logs::LogGroup",
        "AWS::S3::Bucket",
        "AWS::S3::BucketPolicy",
        "AWS::SNS::Subscription",
        "AWS::SNS::Topic",
        "AWS::SQS::Queue",
        "AWS::SQS::QueuePolicy",
        # Empties the bucket, so that it can be deleted.
        "Custom::S3AutoDeleteObjects",
    }


def test_a_function_is_in_one_sub_stack_with_its_queues_role_logs_and_alarm(
    system: SynthesizedStack,
) -> None:
    for function, sub_stack in SUB_STACKS.items():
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
        assert system.sub_stacks[sub_stack] >= {
            id,
            system.queue(function),
            dead_letters,
            system.role(function),
            properties["LoggingConfig"]["LogGroup"]["Ref"],
            source,
            alarm,
        }


def test_the_inbox_is_in_the_sub_stack_of_the_function_that_reads_it(
    system: SynthesizedStack,
) -> None:
    bucket, _ = system.only("AWS::S3::Bucket")
    assert bucket in system.sub_stacks["SplitFiles"]


def test_no_sub_stacks_wait_for_each_other(system: SynthesizedStack) -> None:
    dependencies = dependencies_in(system.parent)
    stacks = sub_stacks_in(system.parent)
    # They do refer to each other, so there is something to look at.
    assert any(dependencies[id] & set(stacks) for id in stacks)
    # CloudFormation would refuse them, but only when the stack is deployed. Raises CycleError.
    TopologicalSorter(dependencies).prepare()


def test_sub_stacks_are_deleted_with_the_system(system: SynthesizedStack) -> None:
    stacks = sub_stacks_in(system.parent)
    assert stacks
    for id, stack in stacks.items():
        for policy in ("DeletionPolicy", "UpdateReplacePolicy"):
            assert stack.get(policy, "Delete") == "Delete", f"{id} outlives the system"


def test_the_deploy_command_is_set_to_list_the_permissions_and_ask(
    system: SynthesizedStack, budget: SynthesizedStack
) -> None:
    # By default `cdk deploy` looks for permissions only in the parent, which has none, and starts
    # without a question. It asks with `any-change`, and with an `allowChange` for that check it
    # reads the sub-stacks and lists their permissions. Tried with version 2.1152.0 of the command.
    options = json.loads((ROOT / "infra/cdk/cdk.json").read_text())
    assert options["requireApproval"] == "any-change"
    [allowed] = options["allowChange"]
    check, _, type = allowed.partition("=")
    assert check == "any-change"

    # The entry must allow nothing, so it names a type that is in no template. The command would add
    # it for its version report, which the templates of the tests never have.
    assert type == "AWS::CDK::Metadata"
    assert options["versionReporting"] is False
    for stack in (system, budget):
        assert type not in {resource["Type"] for resource in stack.template["Resources"].values()}


def test_no_vpc_nat_gateway_or_provisioned_capacity(system: SynthesizedStack) -> None:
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


def test_the_table_has_the_keys_of_the_adapters(system: SynthesizedStack) -> None:
    _, table = system.only("AWS::DynamoDB::Table")
    assert table["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert table["AttributeDefinitions"] == [
        {"AttributeName": "pk", "AttributeType": "S"},
        {"AttributeName": "sk", "AttributeType": "S"},
    ]


def test_every_queue_has_a_dead_letter_queue_that_keeps_messages_for_14_days(
    system: SynthesizedStack,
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


def test_every_dead_letter_queue_has_an_alarm_that_sends_an_email(system: SynthesizedStack) -> None:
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


def test_a_message_stays_hidden_for_six_times_the_time_limit(system: SynthesizedStack) -> None:
    queues = system.resources("AWS::SQS::Queue")
    for function in FUNCTIONS:
        _, properties = system.functions()[function]
        visibility = queues[system.queue(function)]["VisibilityTimeout"]
        assert visibility == 6 * properties["Timeout"]


def test_every_event_source_reports_failures_per_message(system: SynthesizedStack) -> None:
    for source in system.resources("AWS::Lambda::EventSourceMapping").values():
        assert source["FunctionResponseTypes"] == ["ReportBatchItemFailures"]


def test_all_event_sources_together_use_ten_functions_at_most(system: SynthesizedStack) -> None:
    sources = system.resources("AWS::Lambda::EventSourceMapping").values()
    # A source without a limit has no such property, and fails here.
    assert sum(source["ScalingConfig"]["MaximumConcurrency"] for source in sources) <= 10


def test_functions_have_the_settings_of_the_design(system: SynthesizedStack) -> None:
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
    system: SynthesizedStack,
) -> None:
    limits = {name: function["Timeout"] for name, (_, function) in system.functions().items()}
    assert limits["record_events"] == bench_report.RECORD_EVENTS_TIMEOUT_SECONDS
    assert limits["post_parts"] == bench_report.POST_PARTS_TIMEOUT_SECONDS


def test_every_event_source_has_these_settings_and_no_others(system: SynthesizedStack) -> None:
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


def test_only_record_events_may_run_in_a_loop(system: SynthesizedStack) -> None:
    allowed = {
        id
        for id, function in system.resources("AWS::Lambda::Function").items()
        if function.get("RecursiveLoop", "Terminate") != "Terminate"
    }
    record_events, _ = system.functions()["record_events"]
    assert allowed == {record_events}


def test_every_function_including_helpers_logs_to_a_group_in_the_stack(
    system: SynthesizedStack,
) -> None:
    groups = system.resources("AWS::Logs::LogGroup")
    for group in groups.values():
        assert group["RetentionInDays"] == 7

    functions = system.resources("AWS::Lambda::Function").values()
    # The CDK's function that empties the bucket is the fourth.
    assert len(functions) == 4
    used = [function["LoggingConfig"]["LogGroup"] for function in functions]
    assert sorted(used, key=key) == sorted(map(ref, groups), key=key)


def test_no_role_can_create_a_log_group(system: SynthesizedStack) -> None:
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
    [helper_role] = set(roles) - {system.role(function) for function in FUNCTIONS}
    assert helper["Role"] == arn(helper_role)
    logs = arn(helper["LoggingConfig"]["LogGroup"]["Ref"])
    assert system.allowed(helper_role) == {key(logs): {"logs:CreateLogStream", "logs:PutLogEvents"}}


def test_log_groups_are_deleted_after_what_writes_to_them(system: SynthesizedStack) -> None:
    dependencies = system.dependencies()
    for id, function in system.resources("AWS::Lambda::Function").items():
        group = function["LoggingConfig"]["LogGroup"]["Ref"]
        role = function["Role"]["Fn::GetAtt"][0]
        assert group in dependencies[id]
        assert group in dependencies[role]


def test_no_resources_wait_for_each_other(system: SynthesizedStack) -> None:
    # CloudFormation would refuse them, but only when the stack is deployed. Raises CycleError.
    TopologicalSorter(system.dependencies()).prepare()


def test_nothing_is_kept_when_the_stack_is_deleted(system: SynthesizedStack) -> None:
    resources = system.template["Resources"]
    assert resources
    for id, resource in resources.items():
        for policy in ("DeletionPolicy", "UpdateReplacePolicy"):
            assert resource.get(policy, "Delete") == "Delete", f"{id} outlives the stack"
    assert "DeletionProtectionEnabled" not in names_in(resources)
    assert not system.artifact.termination_protection

    # A bucket with files in it cannot be deleted, so a helper empties it first.
    bucket, _ = system.only("AWS::S3::Bucket")
    _, emptied = system.only("Custom::S3AutoDeleteObjects")
    assert emptied["BucketName"] == ref(bucket)


def test_the_bucket_is_private_and_connections_without_tls_are_refused(
    system: SynthesizedStack,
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


def test_encryption_is_the_free_default(system: SynthesizedStack) -> None:
    names = set(names_in(system.template["Resources"]))
    # Keys of our own cost money, and the default can be switched off for a queue.
    assert names.isdisjoint({"KmsMasterKeyId", "KMSMasterKeyID", "KmsKeyId", "SSESpecification"})
    assert "SqsManagedSseEnabled" not in names


def test_new_files_in_the_inbox_are_announced_on_the_files_queue(system: SynthesizedStack) -> None:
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


def test_no_role_of_ours_has_a_wildcard_action(system: SynthesizedStack) -> None:
    for function in FUNCTIONS:
        statements = system.statements(system.role(function))
        assert statements
        for statement in statements:
            assert "NotAction" not in statement
            assert "NotResource" not in statement
            assert not [action for action in as_list(statement["Action"]) if "*" in action]


def test_each_role_allows_what_its_function_needs_and_nothing_else(
    system: SynthesizedStack,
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
                {
                    "dynamodb:GetItem",
                    "dynamodb:Query",
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                },
            ),
            (arn(parts), RECEIVE),
            (arn(parts_dead_letters), SEND),
        ],
    }
    # The loop would pass over a function that is not written out here.
    assert set(expected) == set(FUNCTIONS)
    for function, rights in expected.items():
        _, properties = system.functions()[function]
        logs = arn(properties["LoggingConfig"]["LogGroup"]["Ref"])
        rights.append((logs, {"logs:CreateLogStream", "logs:PutLogEvents"}))
        allowed = system.allowed(system.role(function))
        assert allowed == {key(resource): may for resource, may in rights}


def test_each_function_has_its_own_role_without_managed_policies(system: SynthesizedStack) -> None:
    roles = system.resources("AWS::IAM::Role")
    used = {system.role(function) for function in FUNCTIONS}
    assert len(used) == len(FUNCTIONS)
    for role in used:
        assert "ManagedPolicyArns" not in roles[role]
        [trust] = roles[role]["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "lambda.amazonaws.com"}


@pytest.mark.parametrize(
    ("function", "wiring"),
    [
        ("split_files", split_files_wiring.split_file),
        ("record_events", record_events_wiring.deliver_event),
        ("post_parts", post_parts_wiring.deliver_part),
    ],
    ids=FUNCTIONS,
)
def test_functions_get_the_environment_the_handlers_read(
    system: SynthesizedStack,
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
    }
    read = []

    def read_setting(name: str) -> str:
        read.append(name)
        return "set"

    monkeypatch.setattr(settings, "read", read_setting)
    # Past the cache, which would keep this use case for the tests that follow.
    build: Callable[[], object] = wiring.__wrapped__
    build()

    _, properties = system.functions()[function]
    assert properties["Environment"] == {"Variables": {name: resources[name] for name in read}}


def test_every_handler_name_is_a_real_function(system: SynthesizedStack) -> None:
    for name, (_, properties) in system.functions().items():
        assert properties["Handler"] == f"entrypoints.lambdas.{name}.handler.{name}"
        module, _, attribute = properties["Handler"].rpartition(".")
        assert inspect.isfunction(getattr(importlib.import_module(module), attribute))


def test_the_code_of_the_functions_is_the_src_folder(system: SynthesizedStack) -> None:
    expected = {path.relative_to(SRC) for path in SRC.rglob("*.py")}
    for _, properties in system.functions().values():
        # The CDK uploads the folder `asset.<hash>` as the object `<hash>.zip`.
        package = system.directory / f"asset.{properties['Code']['S3Key'].removesuffix('.zip')}"
        packaged = {path.relative_to(package) for path in package.rglob("*") if path.is_file()}
        assert not [path for path in packaged if "__pycache__" in path.parts]
        assert expected <= packaged


def test_the_outputs_name_what_the_aws_check_needs(system: SynthesizedStack) -> None:
    bucket, _ = system.only("AWS::S3::Bucket")
    table, _ = system.only("AWS::DynamoDB::Table")
    outputs = {name: output["Value"] for name, output in system.template["Outputs"].items()}
    assert outputs == {
        "InboxName": ref(bucket),
        "TableName": ref(table),
        "FilesDeadLettersUrl": ref(system.dead_letters("split_files")),
        "EventsDeadLettersUrl": ref(system.dead_letters("record_events")),
        "PartsDeadLettersUrl": ref(system.dead_letters("post_parts")),
        "EventsQueueUrl": ref(system.queue("record_events")),
        "PartsQueueUrl": ref(system.queue("post_parts")),
    }


def test_the_aws_check_looks_at_every_dead_letter_queue(system: SynthesizedStack) -> None:
    # It would report that there are no dead letters without having looked at a queue left out here.
    outputs = system.template["Outputs"]
    watched = [outputs[name]["Value"] for name in deployed_stack.DEAD_LETTER_OUTPUTS]
    expected = [ref(system.dead_letters(function)) for function in FUNCTIONS]
    assert sorted(watched, key=key) == sorted(expected, key=key)


def test_the_system_stack_is_tagged(system: SynthesizedStack) -> None:
    # CloudFormation passes the tags of a stack on to its resources.
    assert system.artifact.tags == {"project": "settleguard"}


def test_the_stack_fits_any_account_and_region(system: SynthesizedStack) -> None:
    environment = system.artifact.environment
    assert (environment.account, environment.region) == ("unknown-account", "unknown-region")
    # What has to be looked up in an account is listed as missing.
    assert "missing" not in json.loads((system.directory / "manifest.json").read_text())
