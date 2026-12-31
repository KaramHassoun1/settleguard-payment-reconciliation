"""What the stacks of the system share: how they and their resources are called, and their tags."""

import aws_cdk as cdk
from constructs import Construct


class PartStack(cdk.Stack):
    """One part of the system in one environment, called `settleguard-<environment>-<part>`.

    To rename a stack after a deployment would make a new one next to it, with an empty table for
    `storage`, and leave the old one behind.
    """

    def __init__(self, scope: Construct, environment: str, part: str) -> None:
        self._prefix = f"settleguard-{environment}"
        super().__init__(scope, self.name(part))
        # CloudFormation passes the tags of a stack on to its resources. The check for leftovers
        # looks for both.
        tags = cdk.Tags.of(self)
        tags.add("project", "settleguard")
        tags.add("environment", environment)

    def name(self, purpose: str) -> str:
        """What to call a resource. In lower case with hyphens, which every service accepts.

        CloudFormation cannot replace a resource with such a name. A change that needs a new one
        fails, until the name is changed too or the stack is deleted.
        """
        return f"{self._prefix}-{purpose}"
