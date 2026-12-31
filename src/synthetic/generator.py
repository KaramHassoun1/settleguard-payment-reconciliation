"""Seeded windows of payments and settlement rows, with an answer key for their problems.

The answer key and the payments that wait come from the problem chosen for each payment, never from
the matcher, so the two can be checked against each other.
"""

import random
from dataclasses import dataclass, replace
from datetime import date

from domain.events import (
    CURRENCIES,
    Event,
    PaymentCaptured,
    SettlementRow,
    WindowClosed,
)
from domain.matching import ReasonCode, ReconException
from domain.refs import make_ref

MIN_ROWS = 20

# Sorted because the iteration order of a set of strings changes from process to process.
_CURRENCIES = tuple(sorted(CURRENCIES))

# A scenario is the problem given to one payment; None is a clean one.
type Scenario = ReasonCode | None

_PROBLEMS = (
    ReasonCode.GARBLED_REFERENCE,
    ReasonCode.MISSING_IN_LEDGER,
    ReasonCode.DUPLICATE_ROW,
    ReasonCode.CURRENCY_MISMATCH,
    ReasonCode.AMOUNT_MISMATCH,
    ReasonCode.FEE_MISMATCH,
    ReasonCode.MISSING_IN_SETTLEMENT,
)
_CLEAN_PERCENT = 100 - len(_PROBLEMS)  # each problem takes 1 percent of the rest

# These leave a capture without a row that names it, so it waits for one from a later window.
_WAITING = (ReasonCode.GARBLED_REFERENCE, ReasonCode.MISSING_IN_SETTLEMENT)


@dataclass(frozen=True, slots=True)
class Dataset:
    captures: tuple[PaymentCaptured, ...]
    rows: tuple[SettlementRow, ...]
    close: WindowClosed
    answer_key: frozenset[ReconException]
    # Captured without a row, which is not an exception. The answer key leaves them out.
    waiting: frozenset[PaymentCaptured]

    def events(self) -> list[Event]:
        return [*self.captures, *self.rows, self.close]


def generate(
    seed: int,
    rows: int,
    window_id: str = "w1",
    first_ref: int = 1,
    window_date: date = date(2027, 1, 1),
) -> Dataset:
    """Build one window of `rows` settlement rows.

    References are numbered from `first_ref` and stay below `first_ref + 2 * rows`.
    """
    if rows < MIN_ROWS:
        raise ValueError(f"rows must be at least {MIN_ROWS}: {rows}")
    rng = random.Random(seed)
    captures: list[PaymentCaptured] = []
    settlement: list[SettlementRow] = []
    answer_key: list[ReconException] = []
    waiting: list[PaymentCaptured] = []

    for number, scenario in enumerate(_plan(rng, rows), start=first_ref):
        capture = make_capture(rng, window_id, make_ref(number))
        claimed = make_rows(rng, capture, window_id, scenario)
        # An unknown payment is one the provider reports and our books do not hold.
        if scenario is not ReasonCode.MISSING_IN_LEDGER:
            captures.append(capture)
        settlement.extend(claimed)
        answer_key.extend(exceptions_for(scenario, capture, claimed))
        if scenario in _WAITING:
            waiting.append(capture)

    rng.shuffle(captures)
    rng.shuffle(settlement)
    close = WindowClosed(
        f"{window_id}-close", window_id, len(captures), len(settlement), window_date
    )
    return Dataset(
        tuple(captures), tuple(settlement), close, frozenset(answer_key), frozenset(waiting)
    )


def _plan(rng: random.Random, rows: int) -> list[Scenario]:
    """Choose the scenarios: every problem at least once, and exactly `rows` rows in total."""
    plan: list[Scenario] = list(_PROBLEMS)
    rows_left = rows - sum(map(_row_count, plan))
    without_rows = 1
    while rows_left:
        draw = rng.randrange(100)
        scenario = None if draw < _CLEAN_PERCENT else _PROBLEMS[draw - _CLEAN_PERCENT]
        count = _row_count(scenario)
        # The second test keeps the number of references within 2 * rows.
        if count > rows_left or (count == 0 and without_rows == rows):
            continue
        plan.append(scenario)
        rows_left -= count
        without_rows += count == 0
    # So that neither a reference nor a position tells which payments have problems.
    rng.shuffle(plan)
    return plan


def _row_count(scenario: Scenario) -> int:
    if scenario is ReasonCode.MISSING_IN_SETTLEMENT:
        return 0
    return 2 if scenario is ReasonCode.DUPLICATE_ROW else 1


def _event_id(rng: random.Random, window_id: str) -> str:
    # Random rather than sequential, so an ID reveals nothing about its scenario.
    return f"{window_id}-{rng.getrandbits(64):016x}"


def make_capture(rng: random.Random, window_id: str, ref: str) -> PaymentCaptured:
    amount = rng.randint(100, 500_000)
    fee = min(amount, amount * 29 // 1000 + 30)
    currency = rng.choice(_CURRENCIES)
    return PaymentCaptured(_event_id(rng, window_id), window_id, ref, amount, currency, fee)


def make_rows(
    rng: random.Random, capture: PaymentCaptured, window_id: str, scenario: Scenario
) -> list[SettlementRow]:
    """What the provider claims in that window about a payment in the given scenario."""
    if scenario is ReasonCode.MISSING_IN_SETTLEMENT:
        return []

    ref, currency = capture.payment_ref, capture.currency
    gross, fee = capture.amount_minor, capture.expected_fee_minor
    match scenario:
        case ReasonCode.GARBLED_REFERENCE:
            ref = _garble(rng, ref)
        case ReasonCode.CURRENCY_MISMATCH:
            currency = rng.choice([c for c in _CURRENCIES if c != currency])
        case ReasonCode.AMOUNT_MISMATCH:
            gross += rng.randint(1, 100)
        case ReasonCode.FEE_MISMATCH:
            fee += rng.randint(1, 50)

    row = SettlementRow(
        _event_id(rng, window_id),
        window_id,
        ref,
        gross,
        fee,
        gross - fee,
        currency,
    )
    if scenario is ReasonCode.DUPLICATE_ROW:
        return [row, replace(row, event_id=_event_id(rng, window_id))]
    return [row]


def _garble(rng: random.Random, ref: str) -> str:
    """Change one digit, which the check digits always catch."""
    position = rng.choice([i for i, char in enumerate(ref) if char.isdigit()])
    digit = (int(ref[position]) + rng.randint(1, 9)) % 10
    return f"{ref[:position]}{digit}{ref[position + 1 :]}"


def exceptions_for(
    scenario: Scenario, capture: PaymentCaptured, rows: list[SettlementRow]
) -> list[ReconException]:
    """What a correct matcher must report for the rows of a payment in the given scenario."""
    if scenario is None or scenario is ReasonCode.MISSING_IN_SETTLEMENT:
        return []

    def exception(reason: ReasonCode, *events: PaymentCaptured | SettlementRow) -> ReconException:
        return ReconException(rows[0].window_id, reason, tuple(e.evidence for e in events))

    match scenario:
        case ReasonCode.GARBLED_REFERENCE | ReasonCode.MISSING_IN_LEDGER | ReasonCode.DUPLICATE_ROW:
            return [exception(scenario, *rows)]
        case _:
            return [exception(scenario, capture, *rows)]
