"""Reading many items by their keys."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from typing import TYPE_CHECKING

from adapters.dynamodb.client.transactions import MAX_ATTEMPTS, Item, delay_after

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

# The most that DynamoDB takes in one request.
_KEYS_PER_BATCH = 100


def list_items_by_key(
    client: DynamoDBClient,
    table: str,
    keys: Sequence[Item],
    sleep: Callable[[float], None],
    workers: int = 8,
) -> list[Item]:
    """The items that are stored under these keys, in no particular order.

    A key may be named more than once. Raises RuntimeError if DynamoDB keeps leaving some unread.
    """
    # DynamoDB refuses a batch that names a key twice.
    unique = {(key["pk"]["S"], key["sk"]["S"]): key for key in keys}

    def read(batch: Sequence[Item]) -> list[Item]:
        return _get_batch(client, table, batch, sleep)

    with ThreadPoolExecutor(workers) as pool:
        batches = pool.map(read, batched(unique.values(), _KEYS_PER_BATCH, strict=False))
        return [item for items in batches for item in items]


def _get_batch(
    client: DynamoDBClient, table: str, keys: Sequence[Item], sleep: Callable[[float], None]
) -> list[Item]:
    found: list[Item] = []
    unread = keys
    attempt = 1
    while True:
        response = client.batch_get_item(
            RequestItems={table: {"Keys": unread, "ConsistentRead": True}}
        )
        found += response["Responses"].get(table, [])
        # Keys that were throttled, or whose items did not fit in one response of 16 MB. The AWS
        # SDK does not ask for them again.
        if table not in response["UnprocessedKeys"]:
            return found
        unread = response["UnprocessedKeys"][table]["Keys"]
        if attempt == MAX_ATTEMPTS:
            raise RuntimeError(
                f"DynamoDB left {len(unread)} of {len(keys)} keys unread after {attempt} attempts"
            )
        sleep(delay_after(attempt))
        attempt += 1
