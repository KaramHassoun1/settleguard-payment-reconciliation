"""The system on AWS as the check uses it: its ports, and what is left of it once it is deleted."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as NoConnection

from domain.models.message import REASON
from domain.ports.ledger_reader_port import LedgerReaderPort
from domain.ports.window_part_progress_port import WindowPartProgressPort
from external.aws import client as aws
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.s3.adapters.file_s3_adapter import FileS3Adapter

if TYPE_CHECKING:
    from mypy_boto3_cloudformation import CloudFormationClient
    from mypy_boto3_cloudformation.type_defs import StackTypeDef
    from mypy_boto3_cloudwatch import CloudWatchClient
    from mypy_boto3_cloudwatch.type_defs import MetricDataQueryTypeDef
    from mypy_boto3_sqs import SQSClient

# The part of the system in each of its stacks, and the outputs of that stack that the check reads.
OUTPUTS: Mapping[str, tuple[str, ...]] = {
    "alerts": (),
    "storage": ("TableName",),
    "post-parts": ("PartsDeadLettersUrl",),
    "record-events": ("EventsDeadLettersUrl",),
    "split-files": ("InboxName", "FilesDeadLettersUrl"),
}
DEAD_LETTER_OUTPUTS = ("FilesDeadLettersUrl", "EventsDeadLettersUrl", "PartsDeadLettersUrl")
# How many dead letters of a queue are read for their reasons, which is the most that SQS gives at
# once.
_MESSAGES_READ = 10
# Every stack puts these tags on everything in it, the second one with its environment. The budget
# has none, because it is meant to stay.
PROJECT_TAG, PROJECT = "project", "settleguard"
ENVIRONMENT_TAG = "environment"
# The metrics of the table, by the ID they have in a request.
METRICS = {
    "conflicts": "TransactionConflict",
    "throttled": "WriteThrottleEvents",
    "write_units": "ConsumedWriteCapacityUnits",
}

# Answers that have the status of a refusal but pass with time: too many requests, or a file that
# came too slowly.
_PASSING = {
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "RequestThrottled",
    "RequestTimeout",
    "RequestTimeoutException",
    "ThrottledException",
    "Throttling",
    "ThrottlingException",
    "TooManyRequestsException",
}


class DeploymentNotReadyError(Exception):
    """A stack is not there, not ready to be checked, or was out of reach for too long."""


@dataclass(frozen=True)
class Deployment:
    """What the check needs of a deployed system."""

    region: str
    # Writes a file, given its name and lines.
    put: Callable[[str, Iterable[str]], None]
    facts: WindowPartProgressPort
    ledger: LedgerReaderPort
    # How many messages each dead-letter queue holds, without the empty ones.
    dead_letters: Callable[[], dict[str, int]]
    # Why some messages of the named queues were set aside, by the name of the queue. A queue from
    # which no message could be read is left out.
    dead_letter_reasons: Callable[[Collection[str]], dict[str, list[str]]]
    # The sum of each of METRICS between two times, by its ID there. 0 if there is no data, and
    # left out if CloudWatch did not give a complete answer.
    metrics: Callable[[datetime, datetime], Mapping[str, float]]


@dataclass(frozen=True)
class Leftovers:
    """What is left of an environment in one Region."""

    region: str
    # The status of every stack that is still there, by its name.
    stacks: dict[str, str]
    tagged: list[str]
    log_groups: list[str]

    def __bool__(self) -> bool:
        return bool(self.stacks or self.tagged or self.log_groups)


def is_temporary(error: Exception) -> bool:
    """Whether AWS was out of reach or busy, so that the same call can work later."""
    if isinstance(error, ClientError):
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        return status >= 500 or error.response["Error"]["Code"] in _PASSING
    return isinstance(error, NoConnection | HTTPClientError)


def stack_name(part: str, environment: str) -> str:
    return _prefix(environment) + part


def _prefix(environment: str) -> str:
    """How the name of every stack and every function starts."""
    return f"settleguard-{environment}-"


def connect(environment: str) -> Deployment:
    """The ports of an environment, found through the outputs of its stacks."""
    cloudformation = aws.build_cloudformation_client()
    outputs: dict[str, str] = {}
    for part, needed in OUTPUTS.items():
        outputs |= _read_outputs(cloudformation, stack_name(part, environment), needed)
    dynamodb, table = aws.build_dynamodb_client(), outputs["TableName"]
    sqs, cloudwatch = aws.build_sqs_client(), aws.build_cloudwatch_client()
    dead_letter_urls = [outputs[name] for name in DEAD_LETTER_OUTPUTS]
    return Deployment(
        region=cloudformation.meta.region_name,
        put=FileS3Adapter(aws.build_upload_client(), outputs["InboxName"]).save_file,
        facts=FactDynamoDbAdapter(dynamodb, table),
        ledger=LedgerDynamoDbAdapter(dynamodb, table),
        dead_letters=lambda: _count_messages(sqs, dead_letter_urls),
        dead_letter_reasons=lambda queues: _read_reasons(
            sqs, [url for url in dead_letter_urls if _queue_name(url) in queues]
        ),
        metrics=lambda start, end: _sum_metrics(cloudwatch, table, start, end),
    )


def _read_outputs(
    cloudformation: CloudFormationClient, stack: str, needed: Iterable[str]
) -> dict[str, str]:
    """All outputs of a stack. Raises DeploymentNotReadyError if it or a needed one is missing."""
    description = _find_stack(cloudformation, stack)
    if description is None:
        raise DeploymentNotReadyError(
            f"there is no stack {stack} in {cloudformation.meta.region_name}"
        )
    outputs = {
        output["OutputKey"]: output["OutputValue"] for output in description.get("Outputs", [])
    }
    missing = set(needed) - set(outputs)
    if missing:
        raise DeploymentNotReadyError(
            f"stack {stack} is {description['StackStatus']} "
            f"and has no output {', '.join(sorted(missing))}"
        )
    return outputs


def _find_stack(cloudformation: CloudFormationClient, name: str) -> StackTypeDef | None:
    try:
        return cloudformation.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as error:
        # The same code stands for other mistakes, such as a name that no stack can have.
        problem = error.response["Error"]
        if problem["Code"] == "ValidationError" and "does not exist" in problem["Message"]:
            return None
        raise


def _count_messages(sqs: SQSClient, urls: Iterable[str]) -> dict[str, int]:
    """How many messages each queue holds, by its name, without the empty ones."""
    counts = {}
    for url in urls:
        response = sqs.get_queue_attributes(
            QueueUrl=url,
            # The second one counts messages that somebody is looking at.
            AttributeNames=[
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
            ],
        )
        if count := sum(map(int, response["Attributes"].values())):
            counts[_queue_name(url)] = count
    return counts


def _read_reasons(sqs: SQSClient, urls: Iterable[str]) -> dict[str, list[str]]:
    """The reasons that some messages of each queue give, by its name.

    A message that SQS moved by itself gives none. A queue that gave no message is left out.
    """
    reasons = {}
    for url in urls:
        response = sqs.receive_message(
            QueueUrl=url,
            MaxNumberOfMessages=_MESSAGES_READ,
            MessageAttributeNames=[REASON],
            # Whoever looks into the queue next still sees them.
            VisibilityTimeout=0,
            # Without a wait, SQS can answer with nothing although the queue holds a few messages.
            WaitTimeSeconds=1,
        )
        if messages := response.get("Messages"):
            reasons[_queue_name(url)] = [
                message["MessageAttributes"][REASON]["StringValue"]
                for message in messages
                if REASON in message.get("MessageAttributes", {})
            ]
    return reasons


def _queue_name(url: str) -> str:
    return url.rpartition("/")[2]


def _sum_metrics(
    cloudwatch: CloudWatchClient, table: str, start: datetime, end: datetime
) -> dict[str, float]:
    queries: list[MetricDataQueryTypeDef] = [
        {
            "Id": id,
            "MetricStat": {
                "Metric": {
                    "Namespace": "AWS/DynamoDB",
                    "MetricName": name,
                    "Dimensions": [{"Name": "TableName", "Value": table}],
                },
                "Period": 60,
                "Stat": "Sum",
            },
        }
        for id, name in METRICS.items()
    ]
    pages = cloudwatch.get_paginator("get_metric_data").paginate(
        MetricDataQueries=queries, StartTime=start, EndTime=end
    )
    sums: defaultdict[str, float] = defaultdict(float)
    codes: defaultdict[str, list[str]] = defaultdict(list)
    for page in pages:
        for result in page["MetricDataResults"]:
            sums[result["Id"]] += sum(result["Values"])
            codes[result["Id"]].append(result["StatusCode"])
    # PartialData means that the next page has more. Any other code is an error.
    return {
        id: total
        for id, total in sums.items()
        if codes[id][-1] == "Complete" and set(codes[id]) <= {"Complete", "PartialData"}
    }


def find_leftovers(environment: str) -> Leftovers:
    cloudformation = aws.build_cloudformation_client()
    names = [stack_name(part, environment) for part in OUTPUTS]
    found = {name: _find_stack(cloudformation, name) for name in names}
    tagged = [
        resource["ResourceARN"]
        for page in aws.build_tagging_client()
        .get_paginator("get_resources")
        .paginate(
            TagFilters=[
                {"Key": PROJECT_TAG, "Values": [PROJECT]},
                {"Key": ENVIRONMENT_TAG, "Values": [environment]},
            ]
        )
        for resource in page["ResourceTagMappingList"]
    ]
    log_groups = [
        group["logGroupName"]
        for page in aws.build_logs_client()
        .get_paginator("describe_log_groups")
        .paginate(logGroupNamePrefix=f"/aws/lambda/{_prefix(environment)}")
        for group in page["logGroups"]
    ]
    return Leftovers(
        region=cloudformation.meta.region_name,
        stacks={name: stack["StackStatus"] for name, stack in found.items() if stack is not None},
        tagged=tagged,
        log_groups=log_groups,
    )
