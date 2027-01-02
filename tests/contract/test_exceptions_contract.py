"""What every store of exceptions must do for those who find them and put them into cases."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.payment_card import (
    CaseRef,
    ExceptionClosing,
    PaymentCard,
    capture_payment,
    flag_payment_overdue,
    settle_payment,
    settle_payment_by_case,
)
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_garbled_reference_exception,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.models.stored_exception import StoredException
from synthetic.generator import generate
from tests.assembly import AnyExceptions, AnyLedger, build_fact_posting_service

REF = make_ref(1)
C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")

EXCEPTION = ReconciliationException("w9", ExceptionReason.FEE_MISMATCH, (C1.evidence, R1.evidence))
ID = EXCEPTION.exception_id

GARBLED_ROW = replace(R1, payment_ref="PAY-0000000001-96")
OVERDUE = build_missing_in_settlement_exception(C1)


def open_by_a_change(ledger: AnyLedger) -> PaymentCard:
    """Opens OVERDUE, and returns the card of its payment."""
    captured = capture_payment(PaymentCard(REF), C1, date(2027, 1, 1), has_rows=False)
    flagged = flag_payment_overdue(captured.after)
    assert ledger.apply_payment_change(captured)
    assert ledger.apply_payment_change(flagged)
    return flagged.after


def test_an_exception_is_in_one_case_at_most(ledger: AnyLedger, exceptions: AnyExceptions) -> None:
    ledger.open_exception(EXCEPTION)
    assert exceptions.assign_exception_to_case(ID, 7)
    assert exceptions.assign_exception_to_case(ID, 7)  # again changes nothing
    assert not exceptions.assign_exception_to_case(ID, 8)
    exceptions.release_exception_from_case(ID, 8)
    assert exceptions.list_exceptions_by_id([ID])[ID].case == 7
    exceptions.release_exception_from_case(ID, 7)
    assert exceptions.list_exceptions_by_id([ID])[ID].case is None
    assert [*exceptions.list_unassigned_exception_ids()] == [ID]
    exceptions.release_exception_from_case(ID, 7)
    assert [*exceptions.list_unassigned_exception_ids()] == [ID]
    assert exceptions.assign_exception_to_case(ID, 8)


def test_opening_an_exception_again_keeps_its_case(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.open_exception(EXCEPTION)
    assert exceptions.assign_exception_to_case(ID, 7)
    for _ in range(2):
        assert [*exceptions.list_unassigned_exception_ids()] == []
        assert exceptions.list_exceptions_by_id([ID]) == {ID: StoredException(EXCEPTION, 7, None)}
        assert ledger.list_open_exceptions() == [EXCEPTION]
        ledger.open_exception(EXCEPTION)


def test_an_exception_that_a_change_opens_is_unassigned(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    open_by_a_change(ledger)
    id = OVERDUE.exception_id
    assert [*exceptions.list_unassigned_exception_ids()] == [id]
    assert exceptions.list_exceptions_by_id([id]) == {id: StoredException(OVERDUE, None, None)}


def close_by_an_event(ledger: AnyLedger, _: PaymentCard) -> None:
    ledger.close_exception(ExceptionClosing(OVERDUE, R1.evidence))


def close_by_a_case(ledger: AnyLedger, _: PaymentCard) -> None:
    ledger.close_exception(ExceptionClosing(OVERDUE, CaseRef(7)))


def pay(ledger: AnyLedger, card: PaymentCard) -> None:
    assert ledger.apply_payment_change(settle_payment(card, PaymentMatch(C1, R1)))


def approve(ledger: AnyLedger, card: PaymentCard) -> None:
    garbled = build_garbled_reference_exception(GARBLED_ROW)
    assert ledger.apply_payment_change(
        settle_payment_by_case(card, C1, GARBLED_ROW, garbled, CaseRef(7))
    )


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
    end: Callable[[AnyLedger, PaymentCard], None],
    closed_by: Evidence | CaseRef,
    case: int | None,
) -> None:
    id = OVERDUE.exception_id
    card = open_by_a_change(ledger)
    if case is not None:
        assert exceptions.assign_exception_to_case(id, case)

    end(ledger, card)

    closed = {id: StoredException(OVERDUE, None, closed_by)}
    assert exceptions.list_exceptions_by_id([id]) == closed
    assert not exceptions.assign_exception_to_case(id, 7)
    exceptions.release_exception_from_case(id, 7)
    assert exceptions.list_exceptions_by_id([id]) == closed
    assert [*exceptions.list_unassigned_exception_ids()] == []


def test_an_exception_that_is_closed_before_it_is_opened_is_never_unassigned(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.close_exception(ExceptionClosing(EXCEPTION, C1.evidence))
    assert [*exceptions.list_unassigned_exception_ids()] == []
    ledger.open_exception(EXCEPTION)
    assert [*exceptions.list_unassigned_exception_ids()] == []
    assert exceptions.list_exceptions_by_id([ID]) == {
        ID: StoredException(EXCEPTION, None, C1.evidence)
    }


def test_an_unknown_id_is_left_out_and_cannot_be_assigned_or_released(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    assert not exceptions.assign_exception_to_case(ID, 7)
    exceptions.release_exception_from_case(ID, 7)
    assert exceptions.list_exceptions_by_id([ID]) == {}
    assert [*exceptions.list_unassigned_exception_ids()] == []

    # As if nothing had happened.
    ledger.open_exception(EXCEPTION)
    assert ledger.list_open_exceptions() == [EXCEPTION]
    assert [*exceptions.list_unassigned_exception_ids()] == [ID]
    found = exceptions.list_exceptions_by_id([ID, "unknown", ID])
    assert found == {ID: StoredException(EXCEPTION, None, None)}
    assert exceptions.list_exceptions_by_id([]) == {}


def test_an_exception_with_thousands_of_ids_goes_by_its_id_and_shows_the_first_thousand(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    evidence = tuple(Evidence("w1", f"{n:04}") for n in range(3000))
    big = ReconciliationException("w1", ExceptionReason.DUPLICATE_CAPTURE, evidence)
    shown = replace(big, evidence=evidence[:1000])
    id = big.exception_id
    assert shown.exception_id != id

    ledger.open_exception(big)
    assert [*exceptions.list_unassigned_exception_ids()] == [id]
    assert exceptions.assign_exception_to_case(id, 7)
    assert exceptions.list_exceptions_by_id([id]) == {id: StoredException(shown, 7, None)}
    exceptions.release_exception_from_case(id, 7)
    assert exceptions.list_exceptions_by_id([id]) == {id: StoredException(shown, None, None)}
    assert ledger.list_open_exceptions() == [big]

    closing = ExceptionClosing(big, CaseRef(7))
    ledger.close_exception(closing)
    assert exceptions.list_exceptions_by_id([id]) == {id: StoredException(shown, None, CaseRef(7))}
    assert [*exceptions.list_unassigned_exception_ids()] == []
    assert ledger.list_closed_exceptions() == [closing]


def test_of_eight_racing_cases_one_gets_the_exception(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    ledger.open_exception(EXCEPTION)
    cases = range(1, 9)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda case: exceptions.assign_exception_to_case(ID, case), cases))
    assert sorted(results) == [False] * 7 + [True]
    assert exceptions.list_exceptions_by_id([ID])[ID].case == cases[results.index(True)]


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
        ledger.open_exception(exception)
    assert sorted(exceptions.list_unassigned_exception_ids()) == sorted(opened)
    stored = {id: StoredException(e, None, None) for id, e in opened.items()}
    assert exceptions.list_exceptions_by_id(opened) == stored


def test_hundreds_can_be_marked_while_they_are_read(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    opened = {
        e.exception_id: e for e in (replace(EXCEPTION, window_id=f"w{n}") for n in range(250))
    }
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ledger.open_exception, opened.values()))

    found = []
    for id in exceptions.list_unassigned_exception_ids():
        assert exceptions.assign_exception_to_case(id, 7)
        found.append(id)

    assert sorted(found) == sorted(opened)
    assert [*exceptions.list_unassigned_exception_ids()] == []
    assert exceptions.list_exceptions_by_id(found) == {
        id: StoredException(e, 7, None) for id, e in opened.items()
    }


def test_all_open_exceptions_of_a_window_are_unassigned_and_nothing_else(
    ledger: AnyLedger, exceptions: AnyExceptions
) -> None:
    data = generate(1, 60)
    build_fact_posting_service(ledger).post_facts(data.captures, data.rows, data.close.window_date)
    opened = [e.exception_id for e in ledger.list_open_exceptions()]
    assert opened
    assert sorted(exceptions.list_unassigned_exception_ids()) == sorted(opened)
