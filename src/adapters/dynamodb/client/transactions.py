"""Conditional transactions that are retried while they compete with others or are throttled.

`batches.py` shares MAX_ATTEMPTS and `delay_after`, for the keys that DynamoDB leaves unread.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

# With the delays below, about 15 seconds of waiting at most. Throttling can last that long, and a
# message that fails comes back only after minutes.
MAX_ATTEMPTS = 12
FIRST_DELAY_SECONDS = 0.02
# Before the jitter, which can double it.
MAX_DELAY_SECONDS = 1.28

# Reasons that pass with time. The AWS SDK does not retry a transaction cancelled for any of them.
_TEMPORARY_REASONS = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}

type Item = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class TransactionRefusal:
    """The action whose condition stopped a transaction."""

    action: int
    # The item already there, if there is one and the action asked for it with
    # ReturnValuesOnConditionCheckFailure. Empty otherwise.
    stored: Item


def write_transaction(
    client: DynamoDBClient,
    actions: Sequence[TransactWriteItemTypeDef],
    sleep: Callable[[float], None],
) -> TransactionRefusal | None:
    """Write everything and return None, or write nothing and return what refused it.

    The first action is the one that tells a repeated write from a new one. A failed condition
    further on is reported only when the first action is known to be fine.
    """
    attempt = 1
    while True:
        try:
            client.transact_write_items(TransactItems=actions)
            return None
        except ClientError as error:
            reasons: list[Any] = error.response.get("CancellationReasons", [])
            codes = [reason["Code"] for reason in reasons]
            if codes and codes[0] == "ConditionalCheckFailed":
                return TransactionRefusal(0, reasons[0].get("Item", {}))
            # Checked before the other conditions, because these can hide a repeated write.
            if not _is_temporary(error, codes):
                if "ConditionalCheckFailed" in codes and codes[0] == "None":
                    action = codes.index("ConditionalCheckFailed")
                    return TransactionRefusal(action, reasons[action].get("Item", {}))
                raise
            if attempt == MAX_ATTEMPTS:
                raise
        sleep(delay_after(attempt))
        attempt += 1


def delay_after(attempt: int) -> float:
    """The seconds to wait after an attempt, which grow with its number. The first has number 1."""
    # The jitter keeps competing writers from meeting again.
    jitter = random.uniform(1, 2)  # noqa: S311 - not a secret
    return min(MAX_DELAY_SECONDS, FIRST_DELAY_SECONDS * 2 ** (attempt - 1)) * jitter


def _is_temporary(error: ClientError, codes: list[str]) -> bool:
    if error.response["Error"]["Code"] == "TransactionInProgressException":
        return True
    return not _TEMPORARY_REASONS.isdisjoint(codes)
