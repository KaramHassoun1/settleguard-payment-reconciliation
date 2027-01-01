"""Failures of the DynamoDB client, injected around the real one."""

from collections.abc import Iterable
from typing import Any

from botocore.exceptions import ClientError
from mypy_boto3_dynamodb import DynamoDBClient


def client_error(code: str, reasons: Iterable[str] = ()) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "injected"},
        "CancellationReasons": [{"Code": reason} for reason in reasons],
    }
    return ClientError(response, "TransactWriteItems")


def cancelled(first_reason: str, second_reason: str) -> ClientError:
    return client_error("TransactionCanceledException", (first_reason, second_reason))


class FaultyClient:
    """The real client, except that the first calls to transact_write_items fail."""

    def __init__(
        self, client: DynamoDBClient, faults: Iterable[Exception], after_write: bool = False
    ) -> None:
        self._client = client
        self._faults = iter(faults)
        self._after_write = after_write
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def transact_write_items(self, **request: Any) -> Any:
        self.calls += 1
        fault = next(self._faults, None)
        if fault is None or self._after_write:
            response = self._client.transact_write_items(**request)
        if fault is not None:
            raise fault
        return response


class AnswersInPieces:
    """The real client, except that it reads at most `size` items of each batch.

    The other keys come back as unprocessed, as from AWS when it throttles.
    """

    def __init__(self, client: DynamoDBClient, size: int) -> None:
        self._client = client
        self._size = size
        # How many keys each request had.
        self.requests: list[int] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def batch_get_item(self, **request: Any) -> Any:
        [(table, wanted)] = request["RequestItems"].items()
        keys = wanted["Keys"]
        self.requests.append(len(keys))
        now, later = keys[: self._size], keys[self._size :]
        response: Any = {"Responses": {table: []}, "UnprocessedKeys": {}}
        if now:
            part: Any = {table: {**wanted, "Keys": now}}
            response = self._client.batch_get_item(RequestItems=part)
        if later:
            response["UnprocessedKeys"] = {table: {**wanted, "Keys": later}}
        return response
