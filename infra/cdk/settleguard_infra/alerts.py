"""Where the alarms of the system go: a topic that sends an email."""

import aws_cdk as cdk
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct


class AlertsStack(cdk.Stack):
    """Apart from the functions, because each of them has an alarm that uses the topic."""

    def __init__(self, scope: Construct, id: str, *, alert_email: str) -> None:
        super().__init__(scope, id)
        self.topic = sns.Topic(self, "Alerts")
        self.topic.add_subscription(subscriptions.EmailSubscription(alert_email))
