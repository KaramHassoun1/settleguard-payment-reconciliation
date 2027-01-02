"""A simple model of the rules, to compare the ledger with.

It is written from the table under "Rules" in docs/design/milestone-3-late-payments.md, and from the
matching of milestone 1 for what happens within one window. It takes the events as a set, so its
result cannot depend on their order. It shares no code with the matcher and the cards, so that they
cannot share a mistake.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import timedelta
from itertools import chain
from typing import NamedTuple

from domain.models.events import (
    DayStartedEvent,
    Event,
    Evidence,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.journal_entry import JournalEntry, JournalLine
from domain.models.payment_match import ExceptionReason
from domain.models.payment_ref import is_valid_ref

# Stands for each of the correct rows of a payment that is paid in several windows. The first one
# processed settles it, so only their number is known, and not which is named where.
EITHER = Evidence("window of a correct row", "a correct row")

# The window, the reason and the evidence of an exception.
type Reported = tuple[str, ExceptionReason, tuple[object, ...]]

# The exception for each correct row but the one that settled the payment.
SWAPPED: Reported = (EITHER.window_id, ExceptionReason.DUPLICATE_ROW, (EITHER, EITHER))


class Expected(NamedTuple):
    """What has to be the same in any order. Closed exceptions are not in it."""

    statuses: Mapping[str, str]
    waiting: frozenset[str]
    exceptions: Counter[Reported]
    entries: Mapping[str, JournalEntry]  # by ID


class _Payment(NamedTuple):
    """All that names one reference."""

    captures: list[PaymentCapturedEvent]
    rows: dict[str, list[SettlementRow]]  # by window, never an empty list


def expected_result(events: Iterable[Event], waiting_days: int = 7) -> Expected:
    """The result once every window is posted and every day has started.

    Raises ValueError if a reference is captured in more than one window, because then the result
    depends on the order.
    """
    events = set(events)
    dates = {e.window_id: e.window_date for e in events if isinstance(e, WindowClosedEvent)}
    last_day = max((e.day for e in events if isinstance(e, DayStartedEvent)), default=None)

    statuses: dict[str, str] = {}
    waiting: set[str] = set()
    exceptions: Counter[Reported] = Counter()
    entries: dict[str, JournalEntry] = {}

    def report(
        window_id: str, reason: ExceptionReason, *facts: PaymentCapturedEvent | SettlementRow
    ) -> None:
        exceptions[window_id, reason, tuple(sorted(fact.evidence for fact in facts))] += 1

    for ref, (captures, windows) in _payments(events).items():
        if not is_valid_ref(ref):
            for row in chain(*windows.values()):
                report(row.window_id, ExceptionReason.GARBLED_REFERENCE, row)
            continue

        if len(captures) > 1:
            window_id = _only_window(captures)
            report(
                window_id, ExceptionReason.DUPLICATE_CAPTURE, *captures, *windows.pop(window_id, [])
            )
        if len(captures) != 1:
            for row in chain(*windows.values()):
                report(row.window_id, ExceptionReason.MISSING_IN_LEDGER, row)
            continue

        [capture] = captures
        statuses[ref] = "CAPTURED"
        entries[f"capture:{ref}"] = _sale(capture)

        for window_id, rows in windows.items():
            problem = _problem(capture, rows)
            if problem is ExceptionReason.DUPLICATE_ROW:
                report(window_id, problem, capture, *rows)
                continue
            counted, *repeats = rows
            for repeat in repeats:
                report(window_id, ExceptionReason.DUPLICATE_ROW, counted, repeat)
            if problem is not None:
                report(window_id, problem, capture, counted)

        if correct := _correct(capture, windows):
            statuses[ref] = "SETTLED"
            name = correct[0].evidence if len(correct) == 1 else EITHER
            entries[f"settle:{ref}"] = _payout(capture, correct[0], name)
            if len(correct) > 1:
                exceptions[SWAPPED] += len(correct) - 1
        elif not windows:
            overdue_from = dates[capture.window_id] + timedelta(days=waiting_days)
            if last_day is not None and last_day >= overdue_from:
                report(capture.window_id, ExceptionReason.MISSING_IN_SETTLEMENT, capture)
            else:
                waiting.add(ref)

    return Expected(statuses, frozenset(waiting), exceptions, entries)


def interchangeable_rows(events: Iterable[Event]) -> dict[str, frozenset[Evidence]]:
    """The correct rows of each payment that has them in two or more windows, one for each window.

    Which of them settles the payment depends on the order.
    """
    result: dict[str, frozenset[Evidence]] = {}
    for ref, (captures, windows) in _payments(set(events)).items():
        if len(captures) == 1:
            correct = _correct(captures[0], windows)
            if len(correct) > 1:
                result[ref] = frozenset(row.evidence for row in correct)
    return result


def _payments(events: set[Event]) -> dict[str, _Payment]:
    """By reference, garbled ones included. The rows of each window have the lowest ID first."""
    payments: defaultdict[str, _Payment] = defaultdict(lambda: _Payment([], {}))
    for event in events:
        if isinstance(event, PaymentCapturedEvent):
            payments[event.payment_ref].captures.append(event)
        elif isinstance(event, SettlementRow):
            payments[event.payment_ref].rows.setdefault(event.window_id, []).append(event)
    for _, windows in payments.values():
        for rows in windows.values():
            rows.sort(key=lambda row: row.event_id)
    return payments


def _only_window(captures: list[PaymentCapturedEvent]) -> str:
    window_ids = {capture.window_id for capture in captures}
    if len(window_ids) > 1:
        raise ValueError(f"{captures[0].payment_ref} is captured in more than one window")
    return window_ids.pop()


def _correct(
    capture: PaymentCapturedEvent, windows: Mapping[str, list[SettlementRow]]
) -> list[SettlementRow]:
    """The row that counts of each window that pays the capture as it should."""
    return [rows[0] for rows in windows.values() if _problem(capture, rows) is None]


def _problem(capture: PaymentCapturedEvent, rows: list[SettlementRow]) -> ExceptionReason | None:
    """Why the rows of one window do not settle the payment, or None if they do.

    Repeats that say the same are no reason.
    """
    claims = {(row.currency, row.gross_minor, row.fee_minor, row.net_minor) for row in rows}
    if len(claims) > 1:
        return ExceptionReason.DUPLICATE_ROW
    [(currency, gross, fee, net)] = claims
    if currency != capture.currency:
        return ExceptionReason.CURRENCY_MISMATCH
    if (gross, net) != (capture.amount_minor, capture.amount_minor - fee):
        return ExceptionReason.AMOUNT_MISMATCH
    if fee != capture.expected_fee_minor:
        return ExceptionReason.FEE_MISMATCH
    return None


def _sale(capture: PaymentCapturedEvent) -> JournalEntry:
    amount, currency = capture.amount_minor, capture.currency
    lines = (
        JournalLine("provider_receivable", "D", amount, currency),
        JournalLine("merchant_payable", "C", amount, currency),
    )
    ref = capture.payment_ref
    return JournalEntry(f"capture:{ref}", ref, "capture", (capture.evidence,), lines)


def _payout(capture: PaymentCapturedEvent, row: SettlementRow, name: Evidence) -> JournalEntry:
    """`name` is what the entry calls the row."""
    amount, currency = capture.amount_minor, capture.currency
    lines = (
        JournalLine("cash_in_transit", "D", row.net_minor, currency),
        JournalLine("provider_fees", "D", row.fee_minor, currency),
        JournalLine("provider_receivable", "C", amount, currency),
    )
    ref = capture.payment_ref
    # An entry has no line of zero, which a sale without a fee would give.
    kept = tuple(line for line in lines if line.amount_minor != 0)
    return JournalEntry(f"settle:{ref}", ref, "settlement", (capture.evidence, name), kept)
