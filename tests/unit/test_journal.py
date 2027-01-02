import re
from dataclasses import replace
from typing import Any

import pytest

from domain.models.digest import ledger_digest
from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.journal import Entry, Line, capture_entry, settlement_entry, trial_balance
from domain.models.matching import Match, ReasonCode, ReconException
from domain.models.refs import make_ref

REF = make_ref(1)
CAPTURE = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")

DEBIT = Line("provider_receivable", "D", 1000, "USD")
CREDIT = Line("merchant_payable", "C", 1000, "USD")


def entry(*lines: Line) -> Entry:
    return Entry("capture:x", "x", "capture", (Evidence("w1", "c1"),), lines)


def test_capture_entry() -> None:
    assert capture_entry(CAPTURE) == Entry(
        f"capture:{REF}", REF, "capture", (Evidence("w1", "c1"),), (DEBIT, CREDIT)
    )


def test_settlement_entry() -> None:
    assert settlement_entry(Match(CAPTURE, ROW)) == Entry(
        f"settle:{REF}",
        REF,
        "settlement",
        (Evidence("w1", "c1"), Evidence("w1", "r1")),
        (
            Line("cash_in_transit", "D", 970, "USD"),
            Line("provider_fees", "D", 30, "USD"),
            Line("provider_receivable", "C", 1000, "USD"),
        ),
    )


def test_the_same_event_id_in_two_windows_gives_two_different_settlements() -> None:
    first = settlement_entry(Match(CAPTURE, ROW))
    second = settlement_entry(Match(CAPTURE, replace(ROW, window_id="w2")))
    assert first.entry_id == second.entry_id
    assert first != second
    assert second.evidence == (Evidence("w1", "c1"), Evidence("w2", "r1"))


@pytest.mark.parametrize(
    ("fee", "net", "debited"), [(0, 1000, "cash_in_transit"), (1000, 0, "provider_fees")]
)
def test_zero_amounts_are_left_out(fee: int, net: int, debited: str) -> None:
    capture = replace(CAPTURE, expected_fee_minor=fee)
    row = replace(ROW, fee_minor=fee, net_minor=net)
    assert settlement_entry(Match(capture, row)).lines == (
        Line(debited, "D", 1000, "USD"),
        Line("provider_receivable", "C", 1000, "USD"),
    )


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(replace(ROW, currency="EUR"), id="currency"),
        pytest.param(replace(ROW, gross_minor=999, net_minor=969), id="amount"),
        pytest.param(replace(ROW, fee_minor=-30, net_minor=1030), id="negative fee"),
    ],
)
def test_a_row_that_does_not_fit_the_capture_cannot_become_an_entry(row: SettlementRow) -> None:
    with pytest.raises(ValueError):
        settlement_entry(Match(CAPTURE, row))


def test_a_row_for_another_payment_cannot_become_an_entry() -> None:
    # The amounts agree, so only the references tell that the match is wrong.
    other = replace(ROW, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match="reference"):
        settlement_entry(Match(CAPTURE, other))


def test_trial_balance_keeps_accounts_that_net_to_zero() -> None:
    entries = [capture_entry(CAPTURE), settlement_entry(Match(CAPTURE, ROW))]
    assert trial_balance(entries) == {
        ("cash_in_transit", "USD"): 970,
        ("provider_fees", "USD"): 30,
        ("merchant_payable", "USD"): -1000,
        ("provider_receivable", "USD"): 0,
    }


def test_trial_balance_keeps_currencies_apart() -> None:
    entries = [capture_entry(CAPTURE), capture_entry(replace(CAPTURE, currency="JPY"))]
    assert trial_balance(entries) == {
        ("provider_receivable", "USD"): 1000,
        ("merchant_payable", "USD"): -1000,
        ("provider_receivable", "JPY"): 1000,
        ("merchant_payable", "JPY"): -1000,
    }


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param((), id="no lines"),
        pytest.param((DEBIT,), id="one side"),
        pytest.param((DEBIT, replace(CREDIT, amount_minor=999)), id="unequal"),
        pytest.param((DEBIT, replace(CREDIT, currency="EUR")), id="equal only across currencies"),
        pytest.param(
            (replace(DEBIT, amount_minor=0), replace(CREDIT, amount_minor=0)), id="zero lines"
        ),
        pytest.param(
            (replace(DEBIT, amount_minor=-5), replace(CREDIT, amount_minor=-5)), id="negative lines"
        ),
    ],
)
def test_invalid_entries_cannot_be_built(lines: tuple[Line, ...]) -> None:
    with pytest.raises(ValueError):
        entry(*lines)


@pytest.mark.parametrize("amount", [10.0, True, "10"])
def test_line_amount_must_be_an_int(amount: Any) -> None:
    with pytest.raises(TypeError):
        Line("cash_in_transit", "D", amount, "USD")


def test_line_side_must_be_debit_or_credit() -> None:
    side: Any = "X"
    with pytest.raises(ValueError):
        Line("cash_in_transit", side, 10, "USD")


def test_digest_ignores_order_only() -> None:
    first, second = capture_entry(CAPTURE), settlement_entry(Match(CAPTURE, ROW))
    problems = [
        ReconException("w1", ReasonCode.FEE_MISMATCH, (Evidence("w1", "a"),)),
        ReconException("w1", ReasonCode.DUPLICATE_ROW, (Evidence("w1", "b"),)),
    ]
    statuses = {"p1": "CAPTURED", "p2": "SETTLED"}
    digest = ledger_digest([first, second], statuses, problems)

    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    reordered = dict(reversed(statuses.items()))
    assert ledger_digest([second, first], reordered, problems[::-1]) == digest

    others = [
        ledger_digest([first], statuses, problems),
        ledger_digest([first, second, second], statuses, problems),
        ledger_digest(
            [replace(first, evidence=(Evidence("w1", "c2"),)), second], statuses, problems
        ),
        ledger_digest([first, second], {**statuses, "p1": "SETTLED"}, problems),
        ledger_digest([first, second], statuses, problems[:1]),
    ]
    assert digest not in others
    assert len(set(others)) == len(others)
