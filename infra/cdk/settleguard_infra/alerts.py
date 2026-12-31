"""Where the alarms of the system go: a topic that sends an email."""

from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct

from settleguard_infra.part import PartStack


class AlertsStack(PartStack):
    """Apart from the functions, because each of them has an alarm that uses the topic."""

    def __init__(self, scope: Construct, environment: str, *, alert_email: str) -> None:
        super().__init__(scope, environment, "alerts")
        self.topic = sns.Topic(self, "Alerts", topic_name=self.name("alerts"))
        self.topic.add_subscription(subscriptions.EmailSubscription(alert_email))
