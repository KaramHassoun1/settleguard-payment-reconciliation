"""The function `split_files`, with the inbox for the files that it splits and their queue.

The inbox is here and not with the data: the bucket names the queue and the function names the
bucket, so in two stacks they would wait for each other.
"""

from typing import cast

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from entrypoints.lambdas import settings
from entrypoints.lambdas.split_files.handler import split_files
from settleguard_infra.part import PartStack
from settleguard_infra.worker import (
    WRITE_LOGS,
    Queues,
    Worker,
    add_function,
    add_log_group,
    add_queues,
    allow,
)

_WORKER = Worker("SplitFiles", split_files, timeout_minutes=5, batch_size=1, max_concurrency=2)


class SplitFilesStack(PartStack):
    def __init__(
        self, scope: Construct, environment: str, *, alerts: sns.Topic, events: Queues
    ) -> None:
        super().__init__(scope, environment, "split-files")
        self.queues = add_queues(self, "Files", _WORKER, alerts)
        self.inbox = self._inbox(self.queues.main)
        add_function(
            self,
            _WORKER,
            self.queues.main,
            environment={settings.INBOX_BUCKET: self.inbox.bucket_name},
            sends_to={
                settings.EVENTS_QUEUE_URL: events.main,
                settings.EVENTS_DEAD_LETTERS_URL: events.dead_letters,
            },
            # Not `grant_read`, which also allows to list the bucket and adds wildcards.
            permissions=[allow(["s3:GetObject"], self.inbox.arn_for_objects("inbox/*"))],
        )
        cdk.CfnOutput(self, "InboxName", value=self.inbox.bucket_name)

    def _inbox(self, files: sqs.Queue) -> s3.Bucket:
        """The bucket for files, which announces the new ones on a queue."""
        inbox = s3.Bucket(
            self,
            "Inbox",
            # Followed by the account and the Region. No other account can take such a name.
            bucket_name_prefix=self.name("inbox"),
            bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            auto_delete_objects=True,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        self._adapt_the_helper()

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

    def _adapt_the_helper(self) -> None:
        """Name the CDK's function that empties the bucket, and let it log to a group in the stack.

        By default it has no group in the stack, and its role may create one. Its rights on the
        bucket are not in the role but in the policy of the bucket, so they stay.
        """
        name = self.name("empty-inbox")
        helper_logs = add_log_group(self, "EmptyInboxLogs", name)
        provider = self.node.find_child("Custom::S3AutoDeleteObjectsCustomResourceProvider")
        handler = cast(cdk.CfnResource, provider.node.find_child("Handler"))
        handler.add_property_override("FunctionName", name)
        handler.add_property_override("LoggingConfig", {"LogGroup": helper_logs.log_group_name})
        role = cast(cdk.CfnResource, provider.node.find_child("Role"))
        role.add_property_override("RoleName", f"{name}-role")
        role.add_property_deletion_override("ManagedPolicyArns")
        write_logs = iam.PolicyDocument(statements=[allow(WRITE_LOGS, helper_logs.log_group_arn)])
        role.add_property_override(
            "Policies", [{"PolicyName": "WriteLogs", "PolicyDocument": write_logs.to_json()}]
        )
