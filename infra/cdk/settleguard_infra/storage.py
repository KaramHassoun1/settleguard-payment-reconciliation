"""The data of the system: one table with its index.

It is apart from the functions, so that moving or renaming their code never replaces the table.
"""

import aws_cdk as cdk
from aws_cdk import aws_dynamodb as dynamodb
from constructs import Construct

from settleguard_infra.part import PartStack


class StorageStack(PartStack):
    def __init__(self, scope: Construct, environment: str) -> None:
        super().__init__(scope, environment, "storage")
        self.table = dynamodb.Table(
            self,
            "Table",
            table_name=self.name("ledger"),
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        # Holds the exceptions that are open and in no case. The adapters name it too.
        self.table.add_global_secondary_index(
            index_name="open-exceptions",
            partition_key=dynamodb.Attribute(
                name="open_section", type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY,
        )
        cdk.CfnOutput(self, "TableName", value=self.table.table_name)
