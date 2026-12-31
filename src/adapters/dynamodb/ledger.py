"""The ledger in DynamoDB. Conditions inside one transaction are what prevent double-posting."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from datetime import date
from typing import TYPE_CHECKING

from adapters.dynamodb.items import (
    card_key,
    from_card,
    from_closing,
    from_entry,
    from_exception,
    from_kept_row,
    from_waiting,
    is_closed,
    rows_partition,
    to_card,
    to_closing,
    to_entry,
    to_evidence_list,
    to_exception,
    to_row,
    to_waiting,
    waiting_key,
    waiting_partition,
)
from adapters.dynamodb.transactions import Item, transact
from application.ports import (
    ExceptionWriter,
    JournalWriter,
    LedgerReader,
    PaymentCards,
    PostResult,
    RowKeeper,
    WaitingList,
)
from application.waiting import SECTIONS
from domain.errors import PostingConflict
from domain.events import Evidence, SettlementRow
from domain.journal import STATUS_CHANGES, Entry
from domain.matching import ReconException
from domain.payments import Card, Change, Closing

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import PutTypeDef, TransactWriteItemTypeDef

# Without a limit, DynamoDB Local reads the rest of the table into memory for every page, and runs
# out on a large one. On AWS a page is capped at 1 MB anyway.
SCAN_PAGE_SIZE = 5000

_IS_NEW = "attribute_not_exists(pk)"
_IS_NOT_CLOSED = "attribute_not_exists(closed_by)"


def _no_hook(point: str) -> None:
    pass


class DynamoLedger(
    JournalWriter, PaymentCards, RowKeeper, WaitingList, ExceptionWriter, LedgerReader
):
    """`hook` is called with the name of the point that a write has reached, so that tests can stop
    the process there: "before_post" and "after_post" for an entry, "before_change" and
    "after_change" for a change of a card without one, and "before_exception" before an exception
    is opened or closed. The points after a write come only if it wrote something new.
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

    def card(self, payment_ref: str) -> Card:
        response = self._client.get_item(
            TableName=self._table, Key=card_key(payment_ref), ConsistentRead=True
        )
        return to_card(response["Item"]) if "Item" in response else Card(payment_ref)

    def apply(self, change: Change) -> bool:
        kind = "change" if change.entry is None else "post"
        self._hook(f"before_{kind}")
        if transact(self._client, self._actions_of(change), self._sleep) is not None:
            return False
        self._hook(f"after_{kind}")
        return True

    def keep_rows(self, rows: Sequence[SettlementRow]) -> None:
        # The key names the row, and a stored row never changes, so writing again replaces like
        # with like.
        for row in rows:
            self._client.put_item(TableName=self._table, Item=from_kept_row(row))

    def kept_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        partition = rows_partition(payment_ref, window_id)
        return [to_row(item) for item in self._query("pk = :pk", {":pk": partition})]

    def waiting_since(self, section: int, until: date) -> Iterator[str]:
        # A sort key is a date, "#" and a reference. "$" is the character after "#", so this is
        # above every line with the date `until` and below every later one.
        items = self._query(
            "pk = :pk AND sk < :end",
            {":pk": waiting_partition(section), ":end": f"{until.isoformat()}$"},
        )
        for item in items:
            _, payment_ref = to_waiting(item)
            yield payment_ref

    def put_exception(self, e: ReconException) -> None:
        # The keys are derived from the content, so writing again replaces like with like.
        # The main item comes last, so that an exception that can be read is complete.
        for item in from_exception(e):
            self._client.put_item(TableName=self._table, Item=item)

    def open(self, e: ReconException) -> None:
        self._store_exception(from_exception(e), _IS_NEW)

    def close(self, closing: Closing) -> None:
        self._store_exception(from_closing(closing), _IS_NOT_CLOSED)

    def entries(self) -> list[Entry]:
        return [to_entry(item) for item in self._scan("ENTRY")]

    def payment_statuses(self) -> dict[str, str]:
        return {
            item["payment_ref"]["S"]: item["status"]["S"]
            for item in self._scan("PAYMENT")
            if "status" in item
        }

    def cards(self) -> list[Card]:
        return [to_card(item) for item in self._scan("PAYMENT")]

    def waiting(self) -> set[tuple[date, str]]:
        return {
            to_waiting(item)
            for section in range(SECTIONS)
            for item in self._query("pk = :pk", {":pk": waiting_partition(section)})
        }

    def exceptions(self) -> list[ReconException]:
        return [
            to_exception(item, self._evidence(item))
            for item in self._scan("EXC")
            if not is_closed(item)
        ]

    def closed_exceptions(self) -> list[Closing]:
        return [
            to_closing(item, self._evidence(item)) for item in self._scan("EXC") if is_closed(item)
        ]

    def _evidence(self, main: Item) -> tuple[Evidence, ...]:
        """The evidence in the main item, followed by that in its extra items."""
        first = to_evidence_list(main["evidence"])
        if "extra_items" not in main:
            return first
        extras = list(
            self._query(
                "pk = :pk AND begins_with(sk, :evidence)",
                {":pk": main["pk"]["S"], ":evidence": "EVIDENCE#"},
            )
        )
        announced = int(main["extra_items"]["N"])
        if len(extras) < announced:
            raise RuntimeError(
                f"{main['pk']['S']} has {len(extras)} of its {announced} extra evidence items"
            )
        return first + tuple(e for item in extras for e in to_evidence_list(item["evidence"]))

    def _write(self, entry: Entry) -> PostResult:
        refusal = transact(self._client, self._actions(entry), self._sleep)
        if refusal is None:
            return PostResult.POSTED
        if refusal.action == 0:
            if to_entry(refusal.stored) != entry:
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
                    "Item": from_entry(entry),
                    "ConditionExpression": "attribute_not_exists(pk)",
                    "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
                }
            },
            {
                "Update": {
                    "TableName": self._table,
                    "Key": card_key(entry.payment_ref),
                    "ConditionExpression": condition,
                    "UpdateExpression": "SET #status = :after, payment_ref = :ref",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": values,
                }
            },
        ]

    def _actions_of(self, change: Change) -> Sequence[TransactWriteItemTypeDef]:
        """The entry and the card first, as they are what tells an old change from a new one."""
        before, after = change.before, change.after
        actions = []
        if change.entry is not None:
            actions.append(self._put(from_entry(change.entry), _IS_NEW))
        if before.revision == 0:
            actions.append(self._put(from_card(after), _IS_NEW))
        else:
            revision = {":before": {"N": str(before.revision)}}
            actions.append(self._put(from_card(after), "revision = :before", revision))
        actions += self._waiting_actions(before, after)
        # A change names a single capture in its exception, so there are no extra items to write.
        if change.opens is not None:
            [item] = from_exception(change.opens)
            actions.append(self._put(item, _IS_NEW))
        if change.closes is not None:
            [item] = from_closing(change.closes)
            actions.append(self._put(item, _IS_NOT_CLOSED))
        return actions

    def _waiting_actions(self, before: Card, after: Card) -> list[TransactWriteItemTypeDef]:
        """Without conditions: the card in the same transaction says whether the line is there."""
        if before.waiting_date is None and after.waiting_date is not None:
            line = from_waiting(after.payment_ref, after.waiting_date)
            return [{"Put": {"TableName": self._table, "Item": line}}]
        if before.waiting_date is not None and after.waiting_date is None:
            key = waiting_key(before.payment_ref, before.waiting_date)
            return [{"Delete": {"TableName": self._table, "Key": key}}]
        return []

    def _put(
        self, item: Item, condition: str, values: Item | None = None
    ) -> TransactWriteItemTypeDef:
        put: PutTypeDef = {
            "TableName": self._table,
            "Item": item,
            "ConditionExpression": condition,
        }
        if values is not None:
            put["ExpressionAttributeValues"] = values
        return {"Put": put}

    def _store_exception(self, items: Sequence[Item], condition: str) -> None:
        """Write the main item if the condition holds. If it does not, there is nothing to do."""
        self._hook("before_exception")
        *extras, main = items
        # First, so that an exception that can be read is complete. Their keys are derived from the
        # content, so writing again replaces like with like. No transaction includes them.
        for item in extras:
            self._client.put_item(TableName=self._table, Item=item)
        # A transaction for one item, because it is retried when it meets that of a card.
        transact(self._client, [self._put(main, condition)], self._sleep)

    def _query(self, condition: str, values: dict[str, str]) -> Iterator[Item]:
        pages = self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression=condition,
            ExpressionAttributeValues={name: {"S": value} for name, value in values.items()},
            ConsistentRead=True,
        )
        for page in pages:
            yield from page["Items"]

    def _scan(self, sort_key: str) -> Iterator[Item]:
        # The partition as well, because the sort key of a kept row is the ID that a provider gave
        # it, which can be any text.
        pages = self._client.get_paginator("scan").paginate(
            TableName=self._table,
            FilterExpression="sk = :sk AND begins_with(pk, :prefix)",
            ExpressionAttributeValues={":sk": {"S": sort_key}, ":prefix": {"S": f"{sort_key}#"}},
            ConsistentRead=True,
            PaginationConfig={"PageSize": SCAN_PAGE_SIZE},
        )
        for page in pages:
            yield from page["Items"]
