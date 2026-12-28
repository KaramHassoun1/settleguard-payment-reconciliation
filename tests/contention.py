"""The AWS rule on competing transactions, imitated in front of DynamoDB Local.

DynamoDB Local runs one transaction after another, so on its own it never reports a conflict.
"""

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from threading import Lock
from typing import Any

from botocore.exceptions import ClientError
from mypy_boto3_dynamodb import DynamoDBClient

from tests.faults import client_error

type _Key = tuple[str, str, str]


class ContendedClient:
    """The real client, except that writes conflict with the transactions in progress.

    A transaction holds each of its items, including those it only checks, for the whole call and
    `hold_seconds` more. AWS holds them for less time, so this is stricter. A transaction that
    shares an item with one in progress is cancelled and counted in `conflicts`. A single write
    to a held item is refused. This follows the AWS documentation and was not checked on AWS.

    It is kinder than AWS in that it never throttles.
    """

    def __init__(self, client: DynamoDBClient, hold_seconds: float = 0.002) -> None:
        self._client = client
        self._hold_seconds = hold_seconds
        self._lock = Lock()
        self._held: set[_Key] = set()
        self.conflicts = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def transact_write_items(self, **request: Any) -> Any:
        with self._holding([_key_of_action(action) for action in request["TransactItems"]]):
            return self._client.transact_write_items(**request)

    def put_item(self, **request: Any) -> Any:
        self._refuse_if_held(_key(request["TableName"], request["Item"]), "PutItem")
        return self._client.put_item(**request)

    def update_item(self, **request: Any) -> Any:
        self._refuse_if_held(_key(request["TableName"], request["Key"]), "UpdateItem")
        return self._client.update_item(**request)

    def delete_item(self, **request: Any) -> Any:
        self._refuse_if_held(_key(request["TableName"], request["Key"]), "DeleteItem")
        return self._client.delete_item(**request)

    @contextmanager
    def _holding(self, keys: Sequence[_Key]) -> Iterator[None]:
        with self._lock:
            reasons = ["TransactionConflict" if key in self._held else "None" for key in keys]
            if "TransactionConflict" in reasons:
                self.conflicts += 1
                raise client_error("TransactionCanceledException", reasons)
            self._held.update(keys)
        try:
            yield
        finally:
            time.sleep(self._hold_seconds)
            with self._lock:
                self._held.difference_update(keys)

    def _refuse_if_held(self, key: _Key, operation: str) -> None:
        with self._lock:
            held = key in self._held
        if held:
            raise ClientError(
                {"Error": {"Code": "TransactionConflictException", "Message": "imitated"}},
                operation,
            )


def _key_of_action(action: Any) -> _Key:
    # An action has one entry, named after what it does.
    [details] = action.values()
    return _key(details["TableName"], details["Item"] if "Put" in action else details["Key"])


def _key(table: str, attributes: Any) -> _Key:
    return table, attributes["pk"]["S"], attributes["sk"]["S"]
