"""The system on AWS: an inbox in S3, three queues with a function behind each, and one table.

The alerts, the data and each function have a stack of their own, once for every environment.
Nothing in the system bills by the hour, and deleting the stacks leaves nothing behind.
"""

from constructs import Construct

from settleguard_infra.alerts import AlertsStack
from settleguard_infra.post_parts import PostPartsStack
from settleguard_infra.record_events import RecordEventsStack
from settleguard_infra.split_files import SplitFilesStack
from settleguard_infra.storage import StorageStack

# Every copy of the system that may exist. The first one is described if none is asked for.
ENVIRONMENTS = ("dev",)


def add_system(scope: Construct, environment: str, *, alert_email: str) -> None:
    """Add the stacks of one environment."""
    alerts = AlertsStack(scope, environment, alert_email=alert_email).topic
    table = StorageStack(scope, environment).table
    # The last function comes first, because each one sends to the queue of the next.
    parts = PostPartsStack(scope, environment, alerts=alerts, table=table).queues
    events = RecordEventsStack(
        scope, environment, alerts=alerts, table=table, parts=parts.main
    ).queues
    SplitFilesStack(scope, environment, alerts=alerts, events=events)
