"""What every store of exceptions must do for those who find them and put them into cases."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.matching import (
    Match,
    ReasonCode,
    ReconException,
    garbled_reference,
    missing_in_settlement,
)
from domain.models.payments import (
    Card,
    CaseRef,
    Closing,
    capture_payment,
    flag_overdue,
    settle,
    settle_in_case,
)
from domain.models.refs import make_ref
from domain.models.stored_exceptions import StoredException
from synthetic.generator import generate
from tests.assembly import AnyExceptions, AnyLedger, post_facts

REF = make_ref(1)
C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")

EXCEPTION = ReconException("w9", ReasonCode.FEE_MISMATCH, (C1.evidence, R1.evidence))
ID = EXCEPTION.exception_id

GARBLED_ROW = replace(R1, payment_ref="PAY-0000000001-96")
OVERDUE = missing_in_settlement(C1)


def open_by_a_change(ledger: AnyLedger) -> Card:
    """Opens OVERDUE, and returns the card of its payment."""
    captured = capture_payment(Card(REF), C1, date(2027, 1, 1), has_rows=False)
    flagged = flag_overdue(captured.after)
    assert ledger.apply(captured)
    assert ledger.apply(flagged)
    return flagged.after


def test_an_exception_is_in_one_case_at_most(ledger: AnyLedger, exceptions: AnyExceptions) -> None:
    ledger.open(EXCEPTION)
    assert exceptions.assign(ID, 7)
    assert exceptions.assign(ID, 7)  # again changes nothing
    assert not exceptions.assign(ID, 8)
    exceptions.release(ID, 8)
    assert exceptions.exceptions_of([ID])[ID].case == 7
    exceptions.release(ID, 7)
    assert exceptions.exceptions_of([ID])[ID].case is None
    assert [*exceptions.unassigned()] == [ID]
    exceptions.release(ID, 7)
    assert [*exceptions.unassigned()] == [ID]
    assert exceptions.assign(ID, 8)


def test_opening_an_exception_again_keeps_its_case(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.open(EXCEPTION)
    assert exceptions.assign(ID, 7)
    for _ in range(2):
        assert [*exceptions.unassigned()] == []
        assert exceptions.exceptions_of([ID]) == {ID: StoredException(EXCEPTION, 7, None)}
        assert ledger.exceptions() == [EXCEPTION]
        ledger.open(EXCEPTION)


def test_an_exception_that_a_change_opens_is_unassigned(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    open_by_a_change(ledger)
    id = OVERDUE.exception_id
    assert [*exceptions.unassigned()] == [id]
    assert exceptions.exceptions_of([id]) == {id: StoredException(OVERDUE, None, None)}


def close_by_an_event(ledger: AnyLedger, _: Card) -> None:
    ledger.close(Closing(OVERDUE, R1.evidence))


def close_by_a_case(ledger: AnyLedger, _: Card) -> None:
    ledger.close(Closing(OVERDUE, CaseRef(7)))


def pay(ledger: AnyLedger, card: Card) -> None:
    assert ledger.apply(settle(card, Match(C1, R1)))


def approve(ledger: AnyLedger, card: Card) -> None:
    garbled = garbled_reference(GARBLED_ROW)
    assert ledger.apply(settle_in_case(card, C1, GARBLED_ROW, garbled, CaseRef(7)))


@pytest.mark.parametrize("case", [None, 7])
@pytest.mark.parametrize(
    ("end", "closed_by"),
    [
        (close_by_an_event, R1.evidence),
        (close_by_a_case, CaseRef(7)),
        (pay, R1.evidence),
        (approve, CaseRef(7)),
    ],
)
def test_a_closed_exception_leaves_the_index_and_cannot_be_assigned_or_released(
    ledger: AnyLedger,
    exceptions: AnyExceptions,
    end: Callable[[AnyLedger, Card], None],
    closed_by: Evidence | CaseRef,
    case: int | None,
) -> None:
    id = OVERDUE.exception_id
    card = open_by_a_change(ledger)
    if case is not None:
        assert exceptions.assign(id, case)

    end(ledger, card)

    closed = {id: StoredException(OVERDUE, None, closed_by)}
    assert exceptions.exceptions_of([id]) == closed
    assert not exceptions.assign(id, 7)
    exceptions.release(id, 7)
    assert exceptions.exceptions_of([id]) == closed
    assert [*exceptions.unassigned()] == []


def test_an_exception_that_is_closed_before_it_is_opened_is_never_unassigned(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.close(Closing(EXCEPTION, C1.evidence))
    assert [*exceptions.unassigned()] == []
    ledger.open(EXCEPTION)
    assert [*exceptions.unassigned()] == []
    assert exceptions.exceptions_of([ID]) == {ID: StoredException(EXCEPTION, None, C1.evidence)}


def test_an_unknown_id_is_left_out_and_cannot_be_assigned_or_released(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    assert not exceptions.assign(ID, 7)
    exceptions.release(ID, 7)
    assert exceptions.exceptions_of([ID]) == {}
    assert [*exceptions.unassigned()] == []

    # As if nothing had happened.
    ledger.open(EXCEPTION)
    assert ledger.exceptions() == [EXCEPTION]
    assert [*exceptions.unassigned()] == [ID]
    found = exceptions.exceptions_of([ID, "unknown", ID])
    assert found == {ID: StoredException(EXCEPTION, None, None)}
    assert exceptions.exceptions_of([]) == {}


def test_an_exception_with_thousands_of_ids_goes_by_its_id_and_shows_the_first_thousand(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    evidence = tuple(Evidence("w1", f"{n:04}") for n in range(3000))
    big = ReconException("w1", ReasonCode.DUPLICATE_CAPTURE, evidence)
    shown = replace(big, evidence=evidence[:1000])
    id = big.exception_id
    assert shown.exception_id != id

    ledger.open(big)
    assert [*exceptions.unassigned()] == [id]
    assert exceptions.assign(id, 7)
    assert exceptions.exceptions_of([id]) == {id: StoredException(shown, 7, None)}
    exceptions.release(id, 7)
    assert exceptions.exceptions_of([id]) == {id: StoredException(shown, None, None)}
    assert ledger.exceptions() == [big]

    closing = Closing(big, CaseRef(7))
    ledger.close(closing)
    assert exceptions.exceptions_of([id]) == {id: StoredException(shown, None, CaseRef(7))}
    assert [*exceptions.unassigned()] == []
    assert ledger.closed_exceptions() == [closing]


def test_of_eight_racing_cases_one_gets_the_exception(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.open(EXCEPTION)
    cases = range(1, 9)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda case: exceptions.assign(ID, case), cases))
    assert sorted(results) == [False] * 7 + [True]
    assert exceptions.exceptions_of([ID])[ID].case == cases[results.index(True)]


def test_an_id_comes_back_as_it_was_whatever_the_window_is_called(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    window_ids = [
        "a",
        "a:b",
        "a#b",
        "#",
        ":",
        " ",
        "EXC#a",
        "OPEN#00",
        "EVIDENCE#00001",
        "ü支\x00\n",
    ]
    opened = {e.exception_id: e for e in (replace(EXCEPTION, window_id=w) for w in window_ids)}
    for exception in opened.values():
        ledger.open(exception)
    assert sorted(exceptions.unassigned()) == sorted(opened)
    stored = {id: StoredException(e, None, None) for id, e in opened.items()}
    assert exceptions.exceptions_of(opened) == stored


def test_hundreds_can_be_marked_while_they_are_read(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    opened = {
        e.exception_id: e for e in (replace(EXCEPTION, window_id=f"w{n}") for n in range(250))
    }
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ledger.open, opened.values()))

    found = []
    for id in exceptions.unassigned():
        assert exceptions.assign(id, 7)
        found.append(id)

    assert sorted(found) == sorted(opened)
    assert [*exceptions.unassigned()] == []
    assert exceptions.exceptions_of(found) == {
        id: StoredException(e, 7, None) for id, e in opened.items()
    }


def test_all_open_exceptions_of_a_window_are_unassigned_and_nothing_else(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    data = generate(1, 60)
    post_facts(ledger)(data.captures, data.rows, data.close.window_date)
    opened = [e.exception_id for e in ledger.exceptions()]
    assert opened
    assert sorted(exceptions.unassigned()) == sorted(opened)
