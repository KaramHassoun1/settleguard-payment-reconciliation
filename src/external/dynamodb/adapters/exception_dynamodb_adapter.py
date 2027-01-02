"""Finding exceptions in DynamoDB, and marking them with their case.

`LedgerDynamoDbAdapter` opens and closes them. A mark is an attribute of the main item, and a
closing replaces the whole item, so it takes the mark away.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterator
from typing import TYPE_CHECKING

from domain.models.stored_exception import StoredException
from domain.ports.case_assignment_port import CaseAssignmentPort
from domain.ports.exception_finder_port import ExceptionFinderPort
from domain.ports.open_exception_port import OpenExceptionPort
from external.dynamodb.adapters.items import (
    OPEN_INDEX,
    OPEN_SECTIONS,
    exception_id_of,
    exception_key,
    open_section_of,
    to_stored_exception,
)
from external.dynamodb.client.batches import list_items_by_key
from external.dynamodb.client.transactions import Item, write_transaction

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient


class ExceptionDynamoDbAdapter(OpenExceptionPort, ExceptionFinderPort, CaseAssignmentPort):
    def __init__(
        self,
        client: DynamoDBClient,
        table: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._table = table
        self._sleep = sleep

    def list_unassigned_exception_ids(self) -> Iterator[str]:
        for section in OPEN_SECTIONS:
            # DynamoDB has no consistent reads of an index.
            pages = self._client.get_paginator("query").paginate(
                TableName=self._table,
                IndexName=OPEN_INDEX,
                KeyConditionExpression="open_section = :section",
                ExpressionAttributeValues={":section": {"S": section}},
            )
            for page in pages:
                yield from map(exception_id_of, page["Items"])

    def list_exceptions_by_id(self, ids: Collection[str]) -> dict[str, StoredException]:
        keys = [exception_key(id) for id in ids]
        items = list_items_by_key(self._client, self._table, keys, self._sleep)
        return {exception_id_of(item): to_stored_exception(item) for item in items}

    def assign_exception_to_case(self, exception_id: str, case: int) -> bool:
        return self._update(
            exception_id,
            "SET #case = :case REMOVE open_section",
            # An update creates an item that is not there, and a later `open` would find that one.
            "attribute_exists(pk) AND attribute_not_exists(closed_by)"
            " AND (attribute_not_exists(#case) OR #case = :case)",
            {":case": {"N": str(case)}},
        )

    def release_exception_from_case(self, exception_id: str, case: int) -> None:
        self._update(
            exception_id,
            "SET open_section = :section REMOVE #case",
            # Only the item of an open exception has a case.
            "#case = :case",
            {":case": {"N": str(case)}, ":section": {"S": open_section_of(exception_id)}},
        )

    def _update(self, exception_id: str, update: str, condition: str, values: Item) -> bool:
        """Whether the condition held. If it did not, nothing is written."""
        refusal = write_transaction(
            self._client,
            # A transaction for one item, because it is retried when it meets that of a card.
            [
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": exception_key(exception_id),
                        "UpdateExpression": update,
                        "ConditionExpression": condition,
                        # `case` is a reserved word of DynamoDB.
                        "ExpressionAttributeNames": {"#case": "case"},
                        "ExpressionAttributeValues": values,
                    }
                }
            ],
            self._sleep,
        )
        return refusal is None
