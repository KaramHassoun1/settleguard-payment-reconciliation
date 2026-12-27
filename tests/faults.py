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


def cancelled(first_reason: str, second_reason: str, stored: Any = None) -> ClientError:
    """`stored` is the item that failed the first condition."""
    error = client_error("TransactionCanceledException", (first_reason, second_reason))
    if stored is not None:
        reasons: Any = error.response["CancellationReasons"]
        reasons[0]["Item"] = stored
    return error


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
