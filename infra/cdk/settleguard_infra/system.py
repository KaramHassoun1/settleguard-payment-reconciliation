"""The system on AWS: an inbox in S3, three queues with a function behind each, and one table.

The alerts, the data and each function have a stack of their own, once for every environment.
Nothing in the system bills by the hour, and deleting the stacks leaves nothing behind.
"""

import aws_cdk as cdk
from constructs import Construct

from settleguard_infra.alerts import AlertsStack
from settleguard_infra.post_parts import PostPartsStack
from settleguard_infra.record_events import RecordEventsStack
from settleguard_infra.split_files import SplitFilesStack
from settleguard_infra.storage import StorageStack

# Every copy of the system that may exist. The first one is described if none is asked for.
ENVIRONMENTS = ("dev",)


def add_system(scope: Construct, environment: str, *, alert_email: str) -> None:
    """Add the stacks of one environment, called `settleguard-<part>-<environment>`.

    To rename a stack after a deployment would make a new one next to it, with an empty table for
    `storage`, and leave the old one behind.
    """

    def name(part: str) -> str:
        return f"settleguard-{part}-{environment}"

    alerts = AlertsStack(scope, name("alerts"), alert_email=alert_email)
    storage = StorageStack(scope, name("storage"))
    # The last function comes first, because each one sends to the queue of the next.
    post_parts = PostPartsStack(scope, name("post-parts"), alerts=alerts.topic, table=storage.table)
    record_events = RecordEventsStack(
        scope,
        name("record-events"),
        alerts=alerts.topic,
        table=storage.table,
        parts=post_parts.queues.main,
    )
    split_files = SplitFilesStack(
        scope, name("split-files"), alerts=alerts.topic, events=record_events.queues
    )

    # CloudFormation passes the tags of a stack on to its resources. The check for leftovers looks
    # for both.
    for stack in (alerts, storage, post_parts, record_events, split_files):
        tags = cdk.Tags.of(stack)
        tags.add("project", "settleguard")
        tags.add("environment", environment)
