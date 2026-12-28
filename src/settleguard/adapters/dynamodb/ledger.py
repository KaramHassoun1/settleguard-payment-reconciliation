"""The ledger in DynamoDB. Conditions inside one transaction are what prevent double-posting."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from settleguard.adapters.dynamodb.transactions import Item, transact
from settleguard.application.ports import PostResult
from settleguard.domain.errors import PostingConflict
from settleguard.domain.journal import STATUS_CHANGES, Entry, Line
from settleguard.domain.matching import ReasonCode, ReconException

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

# Without a limit, DynamoDB Local reads the rest of the table into memory for every page, and runs
# out on a large one. On AWS a page is capped at 1 MB anyway.
SCAN_PAGE_SIZE = 5000

# An exception lists every event behind it, which can be more than one item holds (400 KB).
EVIDENCE_PER_ITEM = 1000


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
        # The keys are derived from the content, so writing again replaces like with like.
        # The main item comes last, so that an exception that can be read is complete.
        for item in _from_exception(e):
            self._client.put_item(TableName=self._table, Item=item)

    def exceptions(self) -> list[ReconException]:
        return [_to_exception(item, self._evidence_ids(item)) for item in self._scan("EXC")]

    def _evidence_ids(self, main: Item) -> tuple[str, ...]:
        """The IDs in the main item, followed by those in its extra items."""
        ids = _to_ids(main["evidence_ids"])
        if "extra_items" not in main:
            return ids
        pages = self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :evidence)",
            ExpressionAttributeValues={":pk": main["pk"], ":evidence": {"S": "EVIDENCE#"}},
            ConsistentRead=True,
        )
        extras = [item for page in pages for item in page["Items"]]
        announced = int(main["extra_items"]["N"])
        if len(extras) < announced:
            raise RuntimeError(
                f"{main['pk']['S']} has {len(extras)} of its {announced} extra evidence items"
            )
        return ids + tuple(value for item in extras for value in _to_ids(item["evidence_ids"]))

    def _write(self, entry: Entry) -> PostResult:
        refusal = transact(self._client, self._actions(entry), self._sleep)
        if refusal is None:
            return PostResult.POSTED
        if refusal.action == 0:
            if _to_entry(refusal.stored) != entry:
                raise PostingConflict(f"{entry.entry_id} is already posted with other content")
            return PostResult.ALREADY_POSTED
        before, _ = STATUS_CHANGES[entry.kind]
        raise PostingConflict(
            f"{entry.entry_id} needs payment {entry.payment_ref} to be {before or 'new'}"
        )

    def _actions(self, entry: Entry) -> Sequence[TransactWriteItemTypeDef]:
        """The entry first, as it is what tells a repeated post from a new one."""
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

    def _scan(self, sort_key: str) -> Iterator[Item]:
        pages = self._client.get_paginator("scan").paginate(
            TableName=self._table,
            FilterExpression="sk = :sk",
            ExpressionAttributeValues={":sk": {"S": sort_key}},
            ConsistentRead=True,
            PaginationConfig={"PageSize": SCAN_PAGE_SIZE},
        )
        for page in pages:
            yield from page["Items"]


def _key(pk: str, sk: str) -> dict[str, Any]:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


def _from_entry(entry: Entry) -> Item:
    return {
        **_key(f"ENTRY#{entry.entry_id}", "ENTRY"),
        "entry_id": {"S": entry.entry_id},
        "payment_ref": {"S": entry.payment_ref},
        "kind": {"S": entry.kind},
        "evidence_ids": _from_ids(entry.evidence_ids),
        "lines": {"L": [{"M": _from_line(line)} for line in entry.lines]},
    }


def _to_entry(item: Item) -> Entry:
    return Entry(
        entry_id=item["entry_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        kind=item["kind"]["S"],
        evidence_ids=_to_ids(item["evidence_ids"]),
        lines=tuple(_to_line(line["M"]) for line in item["lines"]["L"]),
    )


def _from_line(line: Line) -> Item:
    return {
        "account": {"S": line.account},
        "side": {"S": line.side},
        "amount_minor": {"N": str(line.amount_minor)},
        "currency": {"S": line.currency},
    }


def _to_line(item: Item) -> Line:
    return Line(
        account=item["account"]["S"],
        side=item["side"]["S"],
        amount_minor=int(item["amount_minor"]["N"]),
        currency=item["currency"]["S"],
    )


def _from_exception(e: ReconException) -> list[Item]:
    """The items in the order to write them: any extra items, then the main item."""
    pk = f"EXC#{e.exception_id}"
    first, *rest = [
        e.evidence_ids[start : start + EVIDENCE_PER_ITEM]
        for start in range(0, len(e.evidence_ids), EVIDENCE_PER_ITEM)
    ] or [()]
    main = {
        **_key(pk, "EXC"),
        "window_id": {"S": e.window_id},
        "reason": {"S": e.reason},
        "evidence_ids": _from_ids(first),
    }
    if rest:
        main["extra_items"] = {"N": str(len(rest))}
    extras = [
        {**_key(pk, f"EVIDENCE#{number:05}"), "evidence_ids": _from_ids(ids)}
        for number, ids in enumerate(rest, start=1)
    ]
    return [*extras, main]


def _to_exception(item: Item, evidence_ids: tuple[str, ...]) -> ReconException:
    return ReconException(
        window_id=item["window_id"]["S"],
        reason=ReasonCode(item["reason"]["S"]),
        evidence_ids=evidence_ids,
    )


def _from_ids(ids: Sequence[str]) -> Item:
    return {"L": [{"S": value} for value in ids]}


def _to_ids(attribute: Item) -> tuple[str, ...]:
    return tuple(value["S"] for value in attribute["L"])
