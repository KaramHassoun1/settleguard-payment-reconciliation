"""The ledger in DynamoDB. Conditions inside one transaction are what prevent double-posting."""

import random
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

from botocore.exceptions import ClientError
from mypy_boto3_dynamodb import DynamoDBClient
from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

from settleguard.application.ports import PostResult
from settleguard.domain.errors import PostingConflict
from settleguard.domain.journal import STATUS_CHANGES, Entry, Line
from settleguard.domain.matching import ReasonCode, ReconException

MAX_ATTEMPTS = 8
FIRST_DELAY_SECONDS = 0.02

type _Item = Mapping[str, Any]


def _no_hook(point: str) -> None:
    pass


class DynamoLedger:
    """Implements the Ledger port.

    `hook` is called with "before_post" before each post and with "after_post" after each new
    write, so that tests can stop the process at either point.
    """

    def __init__(
        self,
        client: DynamoDBClient,
        table: str,
        hook: Callable[[str], None] = _no_hook,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._table = table
        self._hook = hook
        self._sleep = sleep

    def post(self, entry: Entry) -> PostResult:
        self._hook("before_post")
        result = self._write(entry)
        if result is PostResult.POSTED:
            self._hook("after_post")
        return result

    def entries(self) -> list[Entry]:
        return [_to_entry(item) for item in self._scan("ENTRY")]

    def payment_statuses(self) -> dict[str, str]:
        return {item["payment_ref"]["S"]: item["status"]["S"] for item in self._scan("PAYMENT")}

    def put_exception(self, e: ReconException) -> None:
        # The key is derived from the content, so writing it again replaces like with like.
        self._client.put_item(TableName=self._table, Item=_from_exception(e))

    def exceptions(self) -> list[ReconException]:
        return [_to_exception(item) for item in self._scan("EXC")]

    def _write(self, entry: Entry) -> PostResult:
        actions = self._actions(entry)
        attempt = 1
        while True:
            try:
                self._client.transact_write_items(TransactItems=actions)
                return PostResult.POSTED
            except ClientError as error:
                if _is_already_posted(error, entry):
                    return PostResult.ALREADY_POSTED
                # Checked before the payment, because a conflict can hide an entry that is posted.
                if not _is_contention(error):
                    _raise_if_payment_refused(error, entry)
                    raise
                if attempt == MAX_ATTEMPTS:
                    raise
            # The jitter keeps competing writers from meeting again.
            self._sleep(FIRST_DELAY_SECONDS * 2 ** (attempt - 1) * random.uniform(1, 2))
            attempt += 1

    def _actions(self, entry: Entry) -> Sequence[TransactWriteItemTypeDef]:
        """The entry and then the payment, the order that the cancellation reasons follow."""
        before, after = STATUS_CHANGES[entry.kind]
        values = {":after": {"S": after}, ":ref": {"S": entry.payment_ref}}
        if before is None:
            condition = "attribute_not_exists(pk)"
        else:
            condition = "#status = :before"
            values[":before"] = {"S": before}
        return [
            {
                "Put": {
                    "TableName": self._table,
                    "Item": _from_entry(entry),
                    "ConditionExpression": "attribute_not_exists(pk)",
                    "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
                }
            },
            {
                "Update": {
                    "TableName": self._table,
                    "Key": _key(f"PAYMENT#{entry.payment_ref}", "PAYMENT"),
                    "ConditionExpression": condition,
                    "UpdateExpression": "SET #status = :after, payment_ref = :ref",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": values,
                }
            },
        ]

    def _scan(self, sort_key: str) -> Iterator[_Item]:
        pages = self._client.get_paginator("scan").paginate(
            TableName=self._table,
            FilterExpression="sk = :sk",
            ExpressionAttributeValues={":sk": {"S": sort_key}},
            ConsistentRead=True,
        )
        for page in pages:
            yield from page["Items"]


def _is_already_posted(error: ClientError, entry: Entry) -> bool:
    """Whether this entry is stored. Raises PostingConflict if its ID holds other content."""
    reasons = error.response.get("CancellationReasons")
    if not reasons or reasons[0]["Code"] != "ConditionalCheckFailed":
        return False
    posted: Any = reasons[0]["Item"]
    if _to_entry(posted) != entry:
        raise PostingConflict(f"{entry.entry_id} is already posted with other content")
    return True


def _is_contention(error: ClientError) -> bool:
    if error.response["Error"]["Code"] == "TransactionInProgressException":
        return True
    return "TransactionConflict" in _reason_codes(error)


def _raise_if_payment_refused(error: ClientError, entry: Entry) -> None:
    # The entry's own condition is ruled out by now, so a failed one is the payment's.
    if "ConditionalCheckFailed" in _reason_codes(error):
        before, _ = STATUS_CHANGES[entry.kind]
        raise PostingConflict(
            f"{entry.entry_id} needs payment {entry.payment_ref} to be {before or 'new'}"
        )


def _reason_codes(error: ClientError) -> list[str]:
    return [reason["Code"] for reason in error.response.get("CancellationReasons", [])]


def _key(pk: str, sk: str) -> dict[str, Any]:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


def _from_entry(entry: Entry) -> _Item:
    return {
        **_key(f"ENTRY#{entry.entry_id}", "ENTRY"),
        "entry_id": {"S": entry.entry_id},
        "payment_ref": {"S": entry.payment_ref},
        "kind": {"S": entry.kind},
        "evidence_ids": _from_ids(entry.evidence_ids),
        "lines": {"L": [{"M": _from_line(line)} for line in entry.lines]},
    }


def _to_entry(item: _Item) -> Entry:
    return Entry(
        entry_id=item["entry_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        kind=item["kind"]["S"],
        evidence_ids=_to_ids(item["evidence_ids"]),
        lines=tuple(_to_line(line["M"]) for line in item["lines"]["L"]),
    )


def _from_line(line: Line) -> _Item:
    return {
        "account": {"S": line.account},
        "side": {"S": line.side},
        "amount_minor": {"N": str(line.amount_minor)},
        "currency": {"S": line.currency},
    }


def _to_line(item: _Item) -> Line:
    return Line(
        account=item["account"]["S"],
        side=item["side"]["S"],
        amount_minor=int(item["amount_minor"]["N"]),
        currency=item["currency"]["S"],
    )


def _from_exception(e: ReconException) -> _Item:
    return {
        **_key(f"EXC#{e.exception_id}", "EXC"),
        "window_id": {"S": e.window_id},
        "reason": {"S": e.reason},
        "evidence_ids": _from_ids(e.evidence_ids),
    }


def _to_exception(item: _Item) -> ReconException:
    return ReconException(
        window_id=item["window_id"]["S"],
        reason=ReasonCode(item["reason"]["S"]),
        evidence_ids=_to_ids(item["evidence_ids"]),
    )


def _from_ids(ids: Sequence[str]) -> _Item:
    return {"L": [{"S": value} for value in ids]}


def _to_ids(attribute: _Item) -> tuple[str, ...]:
    return tuple(value["S"] for value in attribute["L"])
