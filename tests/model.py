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
    DayStarted,
    Event,
    Evidence,
    PaymentCaptured,
    SettlementRow,
    WindowClosed,
)
from domain.models.journal import Entry, Line
from domain.models.matching import ReasonCode
from domain.models.refs import is_valid_ref

# Stands for each of the correct rows of a payment that is paid in several windows. The first one
# processed settles it, so only their number is known, and not which is named where.
EITHER = Evidence("window of a correct row", "a correct row")

# The window, the reason and the evidence of an exception.
type Reported = tuple[str, ReasonCode, tuple[object, ...]]

# The exception for each correct row but the one that settled the payment.
SWAPPED: Reported = (EITHER.window_id, ReasonCode.DUPLICATE_ROW, (EITHER, EITHER))


class Expected(NamedTuple):
    """What has to be the same in any order. Closed exceptions are not in it."""

    statuses: Mapping[str, str]
    waiting: frozenset[str]
    exceptions: Counter[Reported]
    entries: Mapping[str, Entry]  # by ID


class _Payment(NamedTuple):
    """All that names one reference."""

    captures: list[PaymentCaptured]
    rows: dict[str, list[SettlementRow]]  # by window, never an empty list


def expected_result(events: Iterable[Event], waiting_days: int = 7) -> Expected:
    """The result once every window is posted and every day has started.

    Raises ValueError if a reference is captured in more than one window, because then the result
    depends on the order.
    """
    events = set(events)
    dates = {e.window_id: e.window_date for e in events if isinstance(e, WindowClosed)}
    last_day = max((e.day for e in events if isinstance(e, DayStarted)), default=None)

    statuses: dict[str, str] = {}
    waiting: set[str] = set()
    exceptions: Counter[Reported] = Counter()
    entries: dict[str, Entry] = {}

    def report(window_id: str, reason: ReasonCode, *facts: PaymentCaptured | SettlementRow) -> None:
        exceptions[window_id, reason, tuple(sorted(fact.evidence for fact in facts))] += 1

    for ref, (captures, windows) in _payments(events).items():
        if not is_valid_ref(ref):
            for row in chain(*windows.values()):
                report(row.window_id, ReasonCode.GARBLED_REFERENCE, row)
            continue

        if len(captures) > 1:
            window_id = _only_window(captures)
            report(window_id, ReasonCode.DUPLICATE_CAPTURE, *captures, *windows.pop(window_id, []))
        if len(captures) != 1:
            for row in chain(*windows.values()):
                report(row.window_id, ReasonCode.MISSING_IN_LEDGER, row)
            continue

        [capture] = captures
        statuses[ref] = "CAPTURED"
        entries[f"capture:{ref}"] = _sale(capture)

        for window_id, rows in windows.items():
            problem = _problem(capture, rows)
            if problem is ReasonCode.DUPLICATE_ROW:
                report(window_id, problem, capture, *rows)
                continue
            counted, *repeats = rows
            for repeat in repeats:
                report(window_id, ReasonCode.DUPLICATE_ROW, counted, repeat)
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
                report(capture.window_id, ReasonCode.MISSING_IN_SETTLEMENT, capture)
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
        if isinstance(event, PaymentCaptured):
            payments[event.payment_ref].captures.append(event)
        elif isinstance(event, SettlementRow):
            payments[event.payment_ref].rows.setdefault(event.window_id, []).append(event)
    for _, windows in payments.values():
        for rows in windows.values():
            rows.sort(key=lambda row: row.event_id)
    return payments


def _only_window(captures: list[PaymentCaptured]) -> str:
    window_ids = {capture.window_id for capture in captures}
    if len(window_ids) > 1:
        raise ValueError(f"{captures[0].payment_ref} is captured in more than one window")
    return window_ids.pop()


def _correct(
    capture: PaymentCaptured, windows: Mapping[str, list[SettlementRow]]
) -> list[SettlementRow]:
    """The row that counts of each window that pays the capture as it should."""
    return [rows[0] for rows in windows.values() if _problem(capture, rows) is None]


def _problem(capture: PaymentCaptured, rows: list[SettlementRow]) -> ReasonCode | None:
    """Why the rows of one window do not settle the payment, or None if they do.

    Repeats that say the same are no reason.
    """
    claims = {(row.currency, row.gross_minor, row.fee_minor, row.net_minor) for row in rows}
    if len(claims) > 1:
        return ReasonCode.DUPLICATE_ROW
    [(currency, gross, fee, net)] = claims
    if currency != capture.currency:
        return ReasonCode.CURRENCY_MISMATCH
    if (gross, net) != (capture.amount_minor, capture.amount_minor - fee):
        return ReasonCode.AMOUNT_MISMATCH
    if fee != capture.expected_fee_minor:
        return ReasonCode.FEE_MISMATCH
    return None


def _sale(capture: PaymentCaptured) -> Entry:
    amount, currency = capture.amount_minor, capture.currency
    lines = (
        Line("provider_receivable", "D", amount, currency),
        Line("merchant_payable", "C", amount, currency),
    )
    ref = capture.payment_ref
    return Entry(f"capture:{ref}", ref, "capture", (capture.evidence,), lines)


def _payout(capture: PaymentCaptured, row: SettlementRow, name: Evidence) -> Entry:
    """`name` is what the entry calls the row."""
    amount, currency = capture.amount_minor, capture.currency
    lines = (
        Line("cash_in_transit", "D", row.net_minor, currency),
        Line("provider_fees", "D", row.fee_minor, currency),
        Line("provider_receivable", "C", amount, currency),
    )
    ref = capture.payment_ref
    # An entry has no line of zero, which a sale without a fee would give.
    kept = tuple(line for line in lines if line.amount_minor != 0)
    return Entry(f"settle:{ref}", ref, "settlement", (capture.evidence, name), kept)
