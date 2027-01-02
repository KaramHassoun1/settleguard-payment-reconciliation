"""How entries, cards, exceptions, waiting lines and kept rows look as items of the table.

The formats of a capture and a row are here too. The facts of a window use them as well.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from typing import Any

from domain.models.events import (
    Evidence,
    Notice,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.journal_entry import JournalEntry, JournalLine
from domain.models.payment_card import CaseRef, ExceptionClosing, PaymentCard, WaitingStatus
from domain.models.payment_match import ExceptionReason, ReconciliationException
from domain.models.stored_exception import StoredException
from domain.models.waiting_section import calculate_section
from external.dynamodb.client.transactions import Item

# An exception lists every event behind it, which can be more than one item holds (400 KB).
# `StoredException` shows those in the main item, and its docstring names this number.
EVIDENCE_PER_ITEM = 1000

# The index of the exceptions that are open and in no case. Its key is the attribute `open_section`,
# which only the main items of these have. `infra/cdk` names both as well.
OPEN_INDEX = "open-exceptions"
# The values of that attribute. They spread the exceptions, so that no single partition of the index
# takes all writes of a large window. The sections of the waiting list are others, and have a number
# of their own.
OPEN_SECTIONS = tuple(f"OPEN#{number:02}" for number in range(16))


def key(pk: str, sk: str) -> dict[str, Any]:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


def from_entry(entry: JournalEntry) -> Item:
    return {
        **key(f"ENTRY#{entry.entry_id}", "ENTRY"),
        "entry_id": {"S": entry.entry_id},
        "payment_ref": {"S": entry.payment_ref},
        "kind": {"S": entry.kind},
        "evidence": _from_evidence_list(entry.evidence),
        "lines": {"L": [{"M": _from_line(line)} for line in entry.lines]},
    }


def to_entry(item: Item) -> JournalEntry:
    return JournalEntry(
        entry_id=item["entry_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        kind=item["kind"]["S"],
        evidence=to_evidence_list(item["evidence"]),
        lines=tuple(_to_line(line["M"]) for line in item["lines"]["L"]),
    )


def _from_line(line: JournalLine) -> Item:
    return {
        "account": {"S": line.account},
        "side": {"S": line.side},
        "amount_minor": {"N": str(line.amount_minor)},
        "currency": {"S": line.currency},
    }


def _to_line(item: Item) -> JournalLine:
    return JournalLine(
        account=item["account"]["S"],
        side=item["side"]["S"],
        amount_minor=int(item["amount_minor"]["N"]),
        currency=item["currency"]["S"],
    )


def card_key(payment_ref: str) -> dict[str, Any]:
    return key(f"PAYMENT#{payment_ref}", "PAYMENT")


def from_card(card: PaymentCard) -> Item:
    """Without the attributes that are not known yet. DynamoDB has no empty sets either."""
    item: dict[str, Any] = {
        **card_key(card.payment_ref),
        "payment_ref": {"S": card.payment_ref},
        "revision": {"N": str(card.revision)},
    }
    if card.capture is not None:
        item["capture"] = {"M": from_fields(card.capture)}
    if card.window_date is not None:
        item["window_date"] = {"S": card.window_date.isoformat()}
    if card.status is not None:
        item["status"] = {"S": card.status}
    if card.awaiting is not None:
        item["awaiting"] = {"S": card.awaiting}
    if card.settled_by is not None:
        item["settled_by"] = _from_evidence(card.settled_by)
    if card.case is not None:
        item["case"] = {"N": str(card.case)}
    if card.noted_windows:
        item["noted_windows"] = {"SS": sorted(card.noted_windows)}
    return item


def to_card(item: Item) -> PaymentCard:
    return PaymentCard(
        payment_ref=item["payment_ref"]["S"],
        revision=int(item["revision"]["N"]),
        capture=to_capture(item["capture"]["M"]) if "capture" in item else None,
        window_date=_to_date(item["window_date"]) if "window_date" in item else None,
        status=item["status"]["S"] if "status" in item else None,
        awaiting=WaitingStatus(item["awaiting"]["S"]) if "awaiting" in item else None,
        settled_by=_to_evidence(item["settled_by"]) if "settled_by" in item else None,
        case=int(item["case"]["N"]) if "case" in item else None,
        noted_windows=frozenset(item["noted_windows"]["SS"] if "noted_windows" in item else ()),
    )


def waiting_partition(section: int) -> str:
    return f"WAITING#{section:02}"


def waiting_key(payment_ref: str, window_date: date) -> dict[str, Any]:
    # The date first, so that a section is sorted by it.
    sort_key = f"{window_date.isoformat()}#{payment_ref}"
    return key(waiting_partition(calculate_section(payment_ref)), sort_key)


def from_waiting(payment_ref: str, window_date: date) -> Item:
    return {
        **waiting_key(payment_ref, window_date),
        "payment_ref": {"S": payment_ref},
        "window_date": {"S": window_date.isoformat()},
    }


def to_waiting(item: Item) -> tuple[date, str]:
    return _to_date(item["window_date"]), item["payment_ref"]["S"]


def rows_partition(payment_ref: str, window_id: str) -> str:
    # Unambiguous although a window ID can hold a "#": only valid references are kept, and all of
    # those have the same length.
    return f"ROWS#{payment_ref}#{window_id}"


def from_kept_row(row: SettlementRow) -> Item:
    return {**key(rows_partition(row.payment_ref, row.window_id), row.event_id), **from_fields(row)}


def exception_key(exception_id: str) -> dict[str, Any]:
    """Of the main item."""
    return key(f"EXC#{exception_id}", "EXC")


def exception_id_of(item: Item) -> str:
    """From the key, which an entry of the index has too."""
    pk: str = item["pk"]["S"]
    return pk.removeprefix("EXC#")


def open_section_of(exception_id: str) -> str:
    return OPEN_SECTIONS[hashlib.sha256(exception_id.encode()).digest()[0] % len(OPEN_SECTIONS)]


def from_exception(e: ReconciliationException) -> list[Item]:
    """An open exception in no case, as items in the order to write them: any extra items, then the
    main item.
    """
    *extras, main = _without_state(e)
    return [*extras, {**main, "open_section": {"S": open_section_of(exception_id_of(main))}}]


def _without_state(e: ReconciliationException) -> list[Item]:
    """The same items, but they do not say whether the exception is open or closed."""
    pk = f"EXC#{e.exception_id}"
    first, *rest = [
        e.evidence[start : start + EVIDENCE_PER_ITEM]
        for start in range(0, len(e.evidence), EVIDENCE_PER_ITEM)
    ] or [()]
    main = {
        **key(pk, "EXC"),
        "window_id": {"S": e.window_id},
        "reason": {"S": e.reason},
        "evidence": _from_evidence_list(first),
    }
    if rest:
        main["extra_items"] = {"N": str(len(rest))}
    extras = [
        {**key(pk, f"EVIDENCE#{number:05}"), "evidence": _from_evidence_list(chunk)}
        for number, chunk in enumerate(rest, start=1)
    ]
    return [*extras, main]


def to_exception(item: Item, evidence: tuple[Evidence, ...]) -> ReconciliationException:
    return ReconciliationException(
        window_id=item["window_id"]["S"],
        reason=ExceptionReason(item["reason"]["S"]),
        evidence=evidence,
    )


def from_closing(closing: ExceptionClosing) -> list[Item]:
    """The items of the exception, in the same order. The main item says what closed it."""
    *extras, main = _without_state(closing.exception)
    return [*extras, {**main, "closed_by": _from_closer(closing.closed_by)}]


def is_closed(main: Item) -> bool:
    return "closed_by" in main


def to_closing(item: Item, evidence: tuple[Evidence, ...]) -> ExceptionClosing:
    return ExceptionClosing(to_exception(item, evidence), closed_by=_to_closer(item["closed_by"]))


def to_stored_exception(main: Item) -> StoredException:
    """Without the evidence in the extra items."""
    return StoredException(
        exception=to_exception(main, to_evidence_list(main["evidence"])),
        case=int(main["case"]["N"]) if "case" in main else None,
        closed_by=_to_closer(main["closed_by"]) if is_closed(main) else None,
    )


def _from_closer(closer: Evidence | CaseRef) -> Item:
    if isinstance(closer, CaseRef):
        return {"M": {"case": {"N": str(closer.number)}}}
    return _from_evidence(closer)


def _to_closer(attribute: Item) -> Evidence | CaseRef:
    if "case" in attribute["M"]:
        return CaseRef(int(attribute["M"]["case"]["N"]))
    return _to_evidence(attribute)


def _from_evidence(e: Evidence) -> Item:
    return {"M": {"window_id": {"S": e.window_id}, "event_id": {"S": e.event_id}}}


def _to_evidence(attribute: Item) -> Evidence:
    return Evidence(attribute["M"]["window_id"]["S"], attribute["M"]["event_id"]["S"])


def _from_evidence_list(evidence: Sequence[Evidence]) -> Item:
    return {"L": [_from_evidence(e) for e in evidence]}


def to_evidence_list(attribute: Item) -> tuple[Evidence, ...]:
    return tuple(map(_to_evidence, attribute["L"]))


def from_fields(event: PaymentCapturedEvent | SettlementRow | WindowClosedEvent | Notice) -> Item:
    """Event fields are all text, integers or dates. A date is stored as YYYY-MM-DD."""
    return {name: _attribute(value) for name, value in asdict(event).items()}


def _attribute(value: str | int | date) -> dict[str, str]:
    if isinstance(value, int):
        return {"N": str(value)}
    return {"S": value.isoformat() if isinstance(value, date) else value}


def to_capture(item: Item) -> PaymentCapturedEvent:
    return PaymentCapturedEvent(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        amount_minor=int(item["amount_minor"]["N"]),
        currency=item["currency"]["S"],
        expected_fee_minor=int(item["expected_fee_minor"]["N"]),
    )


def to_row(item: Item) -> SettlementRow:
    return SettlementRow(
        event_id=item["event_id"]["S"],
        window_id=item["window_id"]["S"],
        payment_ref=item["payment_ref"]["S"],
        gross_minor=int(item["gross_minor"]["N"]),
        fee_minor=int(item["fee_minor"]["N"]),
        net_minor=int(item["net_minor"]["N"]),
        currency=item["currency"]["S"],
    )


def _to_date(attribute: Item) -> date:
    return date.fromisoformat(attribute["S"])
