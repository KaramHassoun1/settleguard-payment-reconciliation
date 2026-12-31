"""The system on AWS as the check uses it: its ports, and what is left of it once it is deleted."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as NoConnection

from adapters import aws
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from adapters.s3.files import S3Files
from application.ports import LedgerReader, PartProgress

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
# Every stack puts these tags on everything in it, the second one with its environment. The budget
# has none, because it is meant to stay.
PROJECT_TAG, PROJECT = "project", "settleguard"
ENVIRONMENT_TAG = "environment"
# Lambda makes a group with this start for a function that has none. Ours have one in their stack,
# so any that is found is left over. AWS shortens long names, so the environment can be missing.
LAMBDA_LOGS = "/aws/lambda/settleguard-"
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


class CannotRun(Exception):
    """A stack is not there, not ready to be checked, or was out of reach for too long."""


@dataclass(frozen=True)
class Deployment:
    """What the check needs of a deployed system."""

    region: str
    # Writes a file, given its name and lines.
    put: Callable[[str, Iterable[str]], None]
    facts: PartProgress
    ledger: LedgerReader
    # How many messages each dead-letter queue holds, without the empty ones.
    dead_letters: Callable[[], dict[str, int]]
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
    return f"settleguard-{part}-{environment}"


def connect(environment: str) -> Deployment:
    """The ports of an environment, found through the outputs of its stacks."""
    cloudformation = aws.cloudformation_client()
    outputs: dict[str, str] = {}
    for part, needed in OUTPUTS.items():
        outputs |= _read_outputs(cloudformation, stack_name(part, environment), needed)
    dynamodb, table = aws.dynamodb_client(), outputs["TableName"]
    sqs, cloudwatch = aws.sqs_client(), aws.cloudwatch_client()
    return Deployment(
        region=cloudformation.meta.region_name,
        put=S3Files(aws.upload_client(), outputs["InboxName"]).put,
        facts=DynamoFactStore(dynamodb, table),
        ledger=DynamoLedger(dynamodb, table),
        dead_letters=lambda: _count_messages(sqs, [outputs[name] for name in DEAD_LETTER_OUTPUTS]),
        metrics=lambda start, end: _sum_metrics(cloudwatch, table, start, end),
    )


def _read_outputs(
    cloudformation: CloudFormationClient, stack: str, needed: Iterable[str]
) -> dict[str, str]:
    """All outputs of a stack. Raises CannotRun if it is not there or lacks one that is needed."""
    description = _find_stack(cloudformation, stack)
    if description is None:
        raise CannotRun(f"there is no stack {stack} in {cloudformation.meta.region_name}")
    outputs = {
        output["OutputKey"]: output["OutputValue"] for output in description.get("Outputs", [])
    }
    missing = set(needed) - set(outputs)
    if missing:
        raise CannotRun(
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
            counts[url.rpartition("/")[2]] = count
    return counts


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
    cloudformation = aws.cloudformation_client()
    names = [stack_name(part, environment) for part in OUTPUTS]
    found = {name: _find_stack(cloudformation, name) for name in names}
    tagged = [
        resource["ResourceARN"]
        for page in aws.tagging_client()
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
        # Those that CloudFormation names start with the name of their stack.
        for prefix in (LAMBDA_LOGS, *(f"{name}-" for name in names))
        for page in aws.logs_client()
        .get_paginator("describe_log_groups")
        .paginate(logGroupNamePrefix=prefix)
        for group in page["logGroups"]
    ]
    return Leftovers(
        region=cloudformation.meta.region_name,
        stacks={name: stack["StackStatus"] for name, stack in found.items() if stack is not None},
        tagged=tagged,
        log_groups=log_groups,
    )
