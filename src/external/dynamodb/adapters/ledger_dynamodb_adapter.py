"""The ledger in DynamoDB. Conditions inside one transaction are what prevent double-posting."""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterator, Sequence
from datetime import date
from typing import TYPE_CHECKING

from domain.models.events import Evidence, SettlementRow
from domain.models.journal_entry import JournalEntry
from domain.models.payment_card import ExceptionClosing, PaymentCard, PaymentChange
from domain.models.payment_match import ReconciliationException
from domain.models.waiting_section import SECTIONS
from domain.ports.early_row_port import EarlyRowPort
from domain.ports.exception_writer_port import ExceptionWriterPort
from domain.ports.ledger_reader_port import LedgerReaderPort
from domain.ports.payment_card_finder_port import PaymentCardFinderPort
from domain.ports.payment_card_port import PaymentCardPort
from domain.ports.waiting_list_port import WaitingListPort
from external.dynamodb.adapters.items import (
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
from external.dynamodb.client.batches import list_items_by_key
from external.dynamodb.client.transactions import Item, write_transaction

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


class LedgerDynamoDbAdapter(
    PaymentCardPort,
    PaymentCardFinderPort,
    EarlyRowPort,
    WaitingListPort,
    ExceptionWriterPort,
    LedgerReaderPort,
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

    def get_payment_card(self, payment_ref: str) -> PaymentCard:
        response = self._client.get_item(
            TableName=self._table, Key=card_key(payment_ref), ConsistentRead=True
        )
        return to_card(response["Item"]) if "Item" in response else PaymentCard(payment_ref)

    def apply_payment_change(self, change: PaymentChange) -> bool:
        kind = "change" if change.entry is None else "post"
        self._hook(f"before_{kind}")
        if write_transaction(self._client, self._actions_of(change), self._sleep) is not None:
            return False
        self._hook(f"after_{kind}")
        return True

    def list_payment_cards_by_ref(self, payment_refs: Collection[str]) -> dict[str, PaymentCard]:
        keys = [card_key(payment_ref) for payment_ref in payment_refs]
        items = list_items_by_key(self._client, self._table, keys, self._sleep)
        stored = {card.payment_ref: card for card in map(to_card, items)}
        return {ref: stored.get(ref, PaymentCard(ref)) for ref in payment_refs}

    def add_early_rows(self, rows: Sequence[SettlementRow]) -> None:
        # The key names the row, and a stored row never changes, so writing again replaces like
        # with like.
        for row in rows:
            self._client.put_item(TableName=self._table, Item=from_kept_row(row))

    def list_early_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        partition = rows_partition(payment_ref, window_id)
        return [to_row(item) for item in self._query("pk = :pk", {":pk": partition})]

    def list_waiting_payment_refs(self, section: int, until: date) -> Iterator[str]:
        # A sort key is a date, "#" and a reference. "$" is the character after "#", so this is
        # above every line with the date `until` and below every later one.
        items = self._query(
            "pk = :pk AND sk < :end",
            {":pk": waiting_partition(section), ":end": f"{until.isoformat()}$"},
        )
        for item in items:
            _, payment_ref = to_waiting(item)
            yield payment_ref

    def open_exception(self, e: ReconciliationException) -> None:
        self._store_exception(from_exception(e), _IS_NEW)

    def close_exception(self, closing: ExceptionClosing) -> None:
        self._store_exception(from_closing(closing), _IS_NOT_CLOSED)

    def list_entries(self) -> list[JournalEntry]:
        return [to_entry(item) for item in self._scan("ENTRY")]

    def list_payment_statuses(self) -> dict[str, str]:
        return {
            item["payment_ref"]["S"]: item["status"]["S"]
            for item in self._scan("PAYMENT")
            if "status" in item
        }

    def list_payment_cards(self) -> list[PaymentCard]:
        return [to_card(item) for item in self._scan("PAYMENT")]

    def list_waiting_payments(self) -> set[tuple[date, str]]:
        return {
            to_waiting(item)
            for section in range(SECTIONS)
            for item in self._query("pk = :pk", {":pk": waiting_partition(section)})
        }

    def list_open_exceptions(self) -> list[ReconciliationException]:
        return [
            to_exception(item, self._evidence(item))
            for item in self._scan("EXC")
            if not is_closed(item)
        ]

    def list_closed_exceptions(self) -> list[ExceptionClosing]:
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

    def _actions_of(self, change: PaymentChange) -> Sequence[TransactWriteItemTypeDef]:
        """The card first, because after a refusal the caller reads it again.

        AWS documents that while a transaction finishes, some of its items can be read as new and
        others as old. If the entry of another writer refused this change, the card could still be
        the old one, as if the two contradicted each other. With the card first, `write_transaction`
        waits until the card itself is no longer held.
        """
        before, after = change.before, change.after
        actions = []
        if before.revision == 0:
            actions.append(self._put(from_card(after), _IS_NEW))
        else:
            revision = {":before": {"N": str(before.revision)}}
            actions.append(self._put(from_card(after), "revision = :before", revision))
        if change.entry is not None:
            actions.append(self._put(from_entry(change.entry), _IS_NEW))
        actions += self._waiting_actions(before, after)
        # The steps of a card open and close only exceptions about one capture, one row or both, so
        # there are no extra items to write.
        if change.opens is not None:
            [item] = from_exception(change.opens)
            actions.append(self._put(item, _IS_NEW))
        for closing in change.closes:
            [item] = from_closing(closing)
            actions.append(self._put(item, _IS_NOT_CLOSED))
        return actions

    def _waiting_actions(
        self, before: PaymentCard, after: PaymentCard
    ) -> list[TransactWriteItemTypeDef]:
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
        write_transaction(self._client, [self._put(main, condition)], self._sleep)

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
