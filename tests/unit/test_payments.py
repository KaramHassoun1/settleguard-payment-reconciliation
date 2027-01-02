from collections.abc import Callable
from dataclasses import replace
from datetime import date

import pytest

from domain.models.errors import PostingConflictError
from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.journal_entry import (
    build_capture_entry,
    build_settlement_entry,
    calculate_trial_balance,
)
from domain.models.payment_card import (
    CaseRef,
    ExceptionClosing,
    PaymentCard,
    PaymentChange,
    WaitingStatus,
    capture_payment,
    flag_payment_overdue,
    mark_row_wrong,
    note_window_on_card,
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

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)

C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")
LATE = replace(R1, window_id="w9")
WRONG = replace(LATE, gross_minor=1100, net_minor=1070)

NEW = PaymentCard(REF)
NOTED = PaymentCard(REF, revision=1, noted_windows=frozenset({"w2"}))
WAITING = PaymentCard(REF, 1, C1, JAN_1, "CAPTURED", WaitingStatus.WAITING)
OVERDUE = replace(WAITING, revision=2, awaiting=WaitingStatus.OVERDUE)
# Captured, and a row was found that does not settle it.
UNSETTLED = replace(WAITING, revision=2, awaiting=None)
SETTLED = replace(WAITING, revision=2, status="SETTLED", awaiting=None, settled_by=LATE.evidence)

# A sale of 100.00 whose row has a fee of 3.40, where 3.20 was expected.
CAPTURE = replace(C1, amount_minor=10_000, currency="EUR", expected_fee_minor=320)
ROW_WITH_FEE_340 = SettlementRow("r340", "w5", REF, 10_000, 340, 9_660, "EUR")
FEE_MISMATCH = ReconciliationException(
    "w5", ExceptionReason.FEE_MISMATCH, (CAPTURE.evidence, ROW_WITH_FEE_340.evidence)
)
AFTER_WRONG_ROW = replace(UNSETTLED, capture=CAPTURE)

# A correct row, apart from one wrong digit in its reference.
GARBLED_ROW = replace(LATE, payment_ref="PAY-0000000001-96")
GARBLED = build_garbled_reference_exception(GARBLED_ROW)


def test_a_capture_without_a_row_waits() -> None:
    assert capture_payment(NEW, C1, JAN_1, has_rows=False) == PaymentChange(
        before=NEW,
        after=PaymentCard(
            REF,
            revision=1,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            awaiting=WaitingStatus.WAITING,
        ),
        entry=build_capture_entry(C1),
    )


def test_a_capture_with_rows_in_its_window_does_not_wait() -> None:
    assert capture_payment(NEW, C1, JAN_1, has_rows=True) == PaymentChange(
        before=NEW,
        after=PaymentCard(REF, revision=1, capture=C1, window_date=JAN_1, status="CAPTURED"),
        entry=build_capture_entry(C1),
    )


def test_a_capture_whose_rows_came_first_does_not_wait_and_keeps_their_windows() -> None:
    assert capture_payment(NOTED, C1, JAN_1, has_rows=False) == PaymentChange(
        before=NOTED,
        after=PaymentCard(
            REF,
            revision=2,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            noted_windows=frozenset({"w2"}),
        ),
        entry=build_capture_entry(C1),
    )


def test_every_window_that_brings_rows_before_the_capture_is_noted() -> None:
    first = note_window_on_card(NEW, "w2")
    assert first == PaymentChange(before=NEW, after=NOTED)
    assert note_window_on_card(NOTED, "w3") == PaymentChange(
        before=NOTED, after=PaymentCard(REF, revision=2, noted_windows=frozenset({"w2", "w3"}))
    )


@pytest.mark.parametrize("card", [WAITING, UNSETTLED], ids=["waiting", "after a wrong row"])
def test_a_correct_row_settles_a_payment_that_is_not_overdue(card: PaymentCard) -> None:
    assert settle_payment(card, PaymentMatch(C1, LATE)) == PaymentChange(
        before=card,
        after=PaymentCard(
            REF,
            revision=card.revision + 1,
            capture=C1,
            window_date=JAN_1,
            status="SETTLED",
            settled_by=Evidence("w9", "r1"),
        ),
        entry=build_settlement_entry(PaymentMatch(C1, LATE)),
    )


def test_a_correct_row_settles_an_overdue_payment_and_closes_its_exception() -> None:
    assert settle_payment(OVERDUE, PaymentMatch(C1, LATE)) == PaymentChange(
        before=OVERDUE,
        after=PaymentCard(
            REF,
            revision=3,
            capture=C1,
            window_date=JAN_1,
            status="SETTLED",
            settled_by=Evidence("w9", "r1"),
        ),
        entry=build_settlement_entry(PaymentMatch(C1, LATE)),
        closes=(
            ExceptionClosing(
                build_missing_in_settlement_exception(C1), closed_by=Evidence("w9", "r1")
            ),
        ),
    )


def test_a_wrong_row_ends_the_waiting() -> None:
    assert mark_row_wrong(WAITING, WRONG) == PaymentChange(
        before=WAITING,
        after=PaymentCard(REF, revision=2, capture=C1, window_date=JAN_1, status="CAPTURED"),
    )


def test_a_wrong_row_for_an_overdue_payment_closes_its_exception() -> None:
    assert mark_row_wrong(OVERDUE, WRONG) == PaymentChange(
        before=OVERDUE,
        after=PaymentCard(REF, revision=3, capture=C1, window_date=JAN_1, status="CAPTURED"),
        closes=(
            ExceptionClosing(
                build_missing_in_settlement_exception(C1), closed_by=Evidence("w9", "r1")
            ),
        ),
    )


def test_a_waiting_payment_becomes_overdue_with_an_exception() -> None:
    assert flag_payment_overdue(WAITING) == PaymentChange(
        before=WAITING,
        after=PaymentCard(
            REF,
            revision=2,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            awaiting=WaitingStatus.OVERDUE,
        ),
        opens=build_missing_in_settlement_exception(C1),
    )


def test_a_payment_paid_after_it_was_flagged_closes_its_exception() -> None:
    waiting = capture_payment(PaymentCard(REF), C1, JAN_1, has_rows=False).after
    overdue = flag_payment_overdue(waiting)
    assert overdue.opens == build_missing_in_settlement_exception(C1)
    late = replace(R1, window_id="w9")
    settled = settle_payment(overdue.after, PaymentMatch(C1, late))
    assert settled.closes == (
        ExceptionClosing(build_missing_in_settlement_exception(C1), late.evidence),
    )
    assert (settled.after.status, settled.after.awaiting) == ("SETTLED", None)
    assert settled.after.revision == 3


def test_a_case_settles_with_the_fee_on_the_row() -> None:
    change = settle_payment_by_case(
        AFTER_WRONG_ROW, CAPTURE, ROW_WITH_FEE_340, FEE_MISMATCH, CaseRef(7)
    )
    assert change.before == AFTER_WRONG_ROW
    assert change.after == PaymentCard(
        REF,
        revision=3,
        capture=CAPTURE,
        window_date=JAN_1,
        status="SETTLED",
        settled_by=ROW_WITH_FEE_340.evidence,
        case=7,
    )
    assert change.entry is not None
    assert change.entry.entry_id == f"settle:{CAPTURE.payment_ref}"
    assert change.entry.evidence == (CAPTURE.evidence, ROW_WITH_FEE_340.evidence)
    assert calculate_trial_balance([build_capture_entry(CAPTURE), change.entry]) == {
        ("provider_receivable", "EUR"): 0,
        ("merchant_payable", "EUR"): -10_000,
        ("cash_in_transit", "EUR"): 9_660,
        ("provider_fees", "EUR"): 340,
    }
    assert change.opens is None
    assert change.closes == (ExceptionClosing(FEE_MISMATCH, CaseRef(7)),)


def test_a_garbled_row_settles_the_sale_and_closes_both_exceptions() -> None:
    assert settle_payment_by_case(OVERDUE, C1, GARBLED_ROW, GARBLED, CaseRef(7)) == PaymentChange(
        before=OVERDUE,
        after=PaymentCard(
            REF,
            revision=3,
            capture=C1,
            window_date=JAN_1,
            status="SETTLED",
            settled_by=GARBLED_ROW.evidence,
            case=7,
        ),
        # The same entry as for a row with the right reference.
        entry=build_settlement_entry(PaymentMatch(C1, LATE)),
        closes=(
            ExceptionClosing(GARBLED, CaseRef(7)),
            ExceptionClosing(build_missing_in_settlement_exception(C1), CaseRef(7)),
        ),
    )


def test_a_garbled_row_settles_a_sale_that_still_waits() -> None:
    change = settle_payment_by_case(WAITING, C1, GARBLED_ROW, GARBLED, CaseRef(7))
    assert (change.after.status, change.after.case) == ("SETTLED", 7)
    assert (change.before.waiting_date, change.after.waiting_date) == (JAN_1, None)
    assert change.closes == (ExceptionClosing(GARBLED, CaseRef(7)),)


@pytest.mark.parametrize("fee", [0, 10_000])
def test_a_case_settles_with_a_fee_of_nothing_and_of_the_whole_amount(fee: int) -> None:
    row = replace(ROW_WITH_FEE_340, fee_minor=fee, net_minor=10_000 - fee)
    change = settle_payment_by_case(AFTER_WRONG_ROW, CAPTURE, row, FEE_MISMATCH, CaseRef(7))
    assert change.entry is not None
    balance = calculate_trial_balance([build_capture_entry(CAPTURE), change.entry])
    assert balance["provider_receivable", "EUR"] == 0
    assert balance.get(("provider_fees", "EUR"), 0) == fee
    assert balance.get(("cash_in_transit", "EUR"), 0) == 10_000 - fee


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        pytest.param(
            replace(ROW_WITH_FEE_340, currency="USD"),
            "the row is in USD, and the sale in EUR",
            id="currency",
        ),
        pytest.param(
            replace(ROW_WITH_FEE_340, gross_minor=10_100, net_minor=9_760),
            "the row is for 101.00, and the sale for 100.00",
            id="gross",
        ),
        pytest.param(
            replace(ROW_WITH_FEE_340, net_minor=9_659),
            "the net amount of the row is 96.59, and not 100.00 minus the fee of 3.40",
            id="net",
        ),
        pytest.param(
            replace(ROW_WITH_FEE_340, fee_minor=-1, net_minor=10_001),
            "the fee of the row is -0.01, and not between 0 and 100.00",
            id="fee-below-zero",
        ),
        pytest.param(
            replace(ROW_WITH_FEE_340, fee_minor=10_001, net_minor=-1),
            "the fee of the row is 100.01, and not between 0 and 100.00",
            id="fee-above-gross",
        ),
    ],
)
def test_a_row_that_does_not_add_up_settles_nothing_and_says_why(
    row: SettlementRow, problem: str
) -> None:
    with pytest.raises(PostingConflictError) as refusal:
        settle_payment_by_case(AFTER_WRONG_ROW, CAPTURE, row, FEE_MISMATCH, CaseRef(7))
    assert str(refusal.value) == f"{REF} is CAPTURED: {problem}"


def test_an_approval_with_another_capture_settles_nothing_and_says_why() -> None:
    other = replace(CAPTURE, window_id="w2")
    with pytest.raises(PostingConflictError) as refusal:
        settle_payment_by_case(AFTER_WRONG_ROW, other, ROW_WITH_FEE_340, FEE_MISMATCH, CaseRef(7))
    assert str(refusal.value) == f"{REF} is CAPTURED: its capture is not 'c1' of window 'w2'"


def test_only_a_waiting_payment_has_a_date_on_the_waiting_list() -> None:
    assert WAITING.waiting_date == JAN_1
    assert [c.waiting_date for c in (NEW, NOTED, OVERDUE, UNSETTLED, SETTLED)] == [None] * 5


def _capture(card: PaymentCard) -> PaymentChange:
    return capture_payment(card, C1, JAN_1, has_rows=False)


def _note(card: PaymentCard) -> PaymentChange:
    return note_window_on_card(card, "w9")


def _settle(card: PaymentCard) -> PaymentChange:
    return settle_payment(card, PaymentMatch(C1, LATE))


def _settle_another_capture(card: PaymentCard) -> PaymentChange:
    return settle_payment(card, PaymentMatch(replace(C1, window_id="w2"), LATE))


def _find_wrong_row(card: PaymentCard) -> PaymentChange:
    return mark_row_wrong(card, WRONG)


def _settle_in_case(card: PaymentCard) -> PaymentChange:
    return settle_payment_by_case(card, C1, GARBLED_ROW, GARBLED, CaseRef(7))


@pytest.mark.parametrize(
    ("step", "card", "state"),
    [
        pytest.param(_capture, WAITING, "CAPTURED and waiting", id="capture-waiting"),
        pytest.param(_capture, OVERDUE, "CAPTURED and overdue", id="capture-overdue"),
        pytest.param(_capture, UNSETTLED, "CAPTURED", id="capture-unsettled"),
        pytest.param(_capture, SETTLED, "SETTLED", id="capture-settled"),
        pytest.param(_note, WAITING, "CAPTURED and waiting", id="note-waiting"),
        pytest.param(_note, OVERDUE, "CAPTURED and overdue", id="note-overdue"),
        pytest.param(_note, UNSETTLED, "CAPTURED", id="note-unsettled"),
        pytest.param(_note, SETTLED, "SETTLED", id="note-settled"),
        pytest.param(_settle, NEW, "not captured", id="settle-new"),
        pytest.param(_settle, NOTED, "not captured", id="settle-noted"),
        pytest.param(_settle, SETTLED, "SETTLED", id="settle-settled"),
        pytest.param(
            _settle_another_capture, WAITING, "CAPTURED and waiting", id="settle-another-capture"
        ),
        pytest.param(_find_wrong_row, NEW, "not captured", id="wrong-row-new"),
        pytest.param(_find_wrong_row, NOTED, "not captured", id="wrong-row-noted"),
        pytest.param(_find_wrong_row, UNSETTLED, "CAPTURED", id="wrong-row-unsettled"),
        pytest.param(_find_wrong_row, SETTLED, "SETTLED", id="wrong-row-settled"),
        pytest.param(flag_payment_overdue, NEW, "not captured", id="flag-new"),
        pytest.param(flag_payment_overdue, NOTED, "not captured", id="flag-noted"),
        pytest.param(flag_payment_overdue, OVERDUE, "CAPTURED and overdue", id="flag-overdue"),
        pytest.param(flag_payment_overdue, UNSETTLED, "CAPTURED", id="flag-unsettled"),
        pytest.param(flag_payment_overdue, SETTLED, "SETTLED", id="flag-settled"),
        pytest.param(_settle_in_case, NEW, "not captured", id="case-new"),
        pytest.param(_settle_in_case, NOTED, "not captured", id="case-noted"),
        pytest.param(_settle_in_case, SETTLED, "SETTLED", id="case-settled"),
        pytest.param(
            _settle_in_case, replace(SETTLED, case=6), "SETTLED", id="case-settled-by-another"
        ),
    ],
)
def test_a_step_that_the_card_does_not_allow_is_a_conflict(
    step: Callable[[PaymentCard], PaymentChange], card: PaymentCard, state: str
) -> None:
    with pytest.raises(PostingConflictError, match=f"^{REF} is {state}: "):
        step(card)


@pytest.mark.parametrize("card", [NEW, WAITING], ids=["new", "captured"])
def test_the_capture_of_another_payment_does_not_go_on_a_card(card: PaymentCard) -> None:
    other = replace(C1, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match=f"{make_ref(2)}.*{REF}"):
        capture_payment(card, other, JAN_1, has_rows=False)


@pytest.mark.parametrize("card", [NEW, WAITING, OVERDUE], ids=["new", "waiting", "overdue"])
def test_the_row_of_another_payment_does_not_end_the_waiting(card: PaymentCard) -> None:
    other = replace(WRONG, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match=f"{make_ref(2)}.*{REF}"):
        mark_row_wrong(card, other)


@pytest.mark.parametrize("card", [NEW, WAITING, SETTLED], ids=["new", "waiting", "settled"])
def test_a_case_does_not_settle_the_capture_of_another_payment(card: PaymentCard) -> None:
    other = replace(C1, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match=f"{make_ref(2)}.*{REF}"):
        settle_payment_by_case(card, other, GARBLED_ROW, GARBLED, CaseRef(7))


@pytest.mark.parametrize("ref", [make_ref(2), GARBLED_ROW.payment_ref], ids=["valid", "garbled"])
def test_only_a_garbled_row_can_name_another_reference_than_the_card(ref: str) -> None:
    other = replace(ROW_WITH_FEE_340, payment_ref=ref)
    with pytest.raises(ValueError, match=f"{ref}.*{REF}"):
        settle_payment_by_case(AFTER_WRONG_ROW, CAPTURE, other, FEE_MISMATCH, CaseRef(7))


@pytest.mark.parametrize(
    "reason",
    sorted(
        set(ExceptionReason) - {ExceptionReason.FEE_MISMATCH, ExceptionReason.GARBLED_REFERENCE}
    ),
)
def test_a_case_settles_for_no_other_reason(reason: ExceptionReason) -> None:
    # The row adds up and the exception names it, so that only the reason is wrong.
    exception = replace(FEE_MISMATCH, reason=reason)
    with pytest.raises(ValueError, match=f"a case cannot settle a payment for {reason}"):
        settle_payment_by_case(AFTER_WRONG_ROW, CAPTURE, ROW_WITH_FEE_340, exception, CaseRef(7))


@pytest.mark.parametrize(
    "exception",
    [
        build_garbled_reference_exception(replace(GARBLED_ROW, event_id="r2")),
        build_garbled_reference_exception(replace(GARBLED_ROW, window_id="w8")),
        build_missing_in_settlement_exception(C1),
    ],
    ids=["another-row", "another-window", "overdue"],
)
def test_a_case_does_not_close_an_exception_that_does_not_name_the_row(
    exception: ReconciliationException,
) -> None:
    with pytest.raises(ValueError, match=r"does not name the row 'r1' of window 'w9'"):
        settle_payment_by_case(OVERDUE, C1, LATE, exception, CaseRef(7))
