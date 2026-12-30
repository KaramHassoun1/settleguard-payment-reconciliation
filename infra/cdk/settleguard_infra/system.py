"""The system on AWS: an inbox in S3, three queues with a function behind each, and one table.

The data and each function have a sub-stack of their own. Nothing in the system bills by the hour,
and deleting the stack leaves nothing behind.
"""

from typing import cast

import aws_cdk as cdk
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct

from settleguard_infra.post_parts import PostPartsStack
from settleguard_infra.record_events import RecordEventsStack
from settleguard_infra.split_files import SplitFilesStack
from settleguard_infra.storage import StorageStack


class SystemStack(cdk.Stack):
    def __init__(self, scope: Construct, id: str, *, alert_email: str) -> None:
        super().__init__(scope, id)
        cdk.Tags.of(self).add("project", "settleguard")

        alerts = sns.Topic(self, "Alerts")
        alerts.add_subscription(subscriptions.EmailSubscription(alert_email))

        storage = StorageStack(self, "Storage")
        # The last function comes first, because each one sends to the queue of the next.
        post_parts = PostPartsStack(self, "PostParts", alerts=alerts, table=storage.table)
        record_events = RecordEventsStack(
            self,
            "RecordEvents",
            alerts=alerts,
            table=storage.table,
            parts=post_parts.queues.main,
        )
        split_files = SplitFilesStack(
            self, "SplitFiles", alerts=alerts, events=record_events.queues
        )

        # AWS builds the name of everything in a sub-stack from this ID. The one that the CDK makes
        # is long and says everything twice. With this one, names start with
        # `SettleGuard-RecordEvents-`. To change it after a deployment would replace all that is in
        # the sub-stacks, and with it the table.
        for sub_stack in (storage, post_parts, record_events, split_files):
            resource = cast(cdk.CfnResource, sub_stack.nested_stack_resource)
            resource.override_logical_id(sub_stack.node.id)

        outputs = {
            "InboxName": split_files.inbox.bucket_name,
            "TableName": storage.table.table_name,
            "FilesDeadLettersUrl": split_files.queues.dead_letters.queue_url,
            "EventsDeadLettersUrl": record_events.queues.dead_letters.queue_url,
            "PartsDeadLettersUrl": post_parts.queues.dead_letters.queue_url,
            "EventsQueueUrl": record_events.queues.main.queue_url,
            "PartsQueueUrl": post_parts.queues.main.queue_url,
        }
        for name, value in outputs.items():
            cdk.CfnOutput(self, name, value=value)
