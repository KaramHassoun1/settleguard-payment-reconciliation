from dataclasses import replace
from datetime import date

import pytest

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.garbled_reference import list_payments_for_garbled_rows
from domain.models.payment_card import PaymentCard, WaitingStatus
from domain.models.payment_ref import make_ref

SALE = make_ref(1)  # PAY-0000000001-95
OTHER_SALE = make_ref(2)  # PAY-0000000002-92
GARBLED = "PAY-0000000001-96"  # similar to SALE alone
BETWEEN = "PAY-0000000001-92"  # similar to both

CAPTURE = PaymentCapturedEvent("c1", "w1", SALE, 1000, "USD", 30)
WAITING = PaymentCard(SALE, 1, CAPTURE, date(2027, 1, 1), "CAPTURED", WaitingStatus.WAITING)
OVERDUE = replace(WAITING, revision=2, awaiting=WaitingStatus.OVERDUE)
HAD_A_ROW = replace(WAITING, revision=2, awaiting=None)
SETTLED = replace(HAD_A_ROW, status="SETTLED", settled_by=Evidence("w1", "r9"))
UNKNOWN = PaymentCard(SALE)
NOTED = PaymentCard(SALE, revision=1, noted_windows=frozenset({"w1"}))

OTHER_CAPTURE = replace(CAPTURE, event_id="c2", payment_ref=OTHER_SALE)
OTHER_WAITING = replace(WAITING, payment_ref=OTHER_SALE, capture=OTHER_CAPTURE)
OTHER_SETTLED = replace(SETTLED, payment_ref=OTHER_SALE, capture=OTHER_CAPTURE)
# A row came first, then the capture.
OTHER_CAPTURED_LATE = replace(OTHER_WAITING, awaiting=None, noted_windows=frozenset({"w2"}))
BOTH = {SALE: WAITING, OTHER_SALE: OTHER_WAITING}

ROW = SettlementRow("r1", "w2", GARBLED, 1000, 30, 970, "USD")
ROW_BETWEEN = replace(ROW, event_id="r2", payment_ref=BETWEEN)


@pytest.mark.parametrize("card", [WAITING, OVERDUE], ids=["waiting", "overdue"])
def test_the_one_sale_that_fits_is_found(card: PaymentCard) -> None:
    assert list_payments_for_garbled_rows([ROW], {SALE: card}) == {ROW.evidence: SALE}


@pytest.mark.parametrize(
    "card",
    [
        pytest.param(UNKNOWN, id="unknown"),
        pytest.param(NOTED, id="not-captured"),
        pytest.param(HAD_A_ROW, id="had-a-row"),
        pytest.param(SETTLED, id="settled"),
    ],
)
def test_a_sale_that_waits_for_no_row_is_not_found(card: PaymentCard) -> None:
    assert list_payments_for_garbled_rows([ROW], {SALE: card}) == {}


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(replace(ROW, currency="EUR"), id="currency"),
        pytest.param(replace(ROW, gross_minor=1100, net_minor=1070), id="amount"),
        pytest.param(replace(ROW, net_minor=900), id="does-not-add-up"),
        pytest.param(replace(ROW, fee_minor=40, net_minor=960), id="fee"),
    ],
)
def test_a_sale_with_other_terms_than_the_row_does_not_fit(row: SettlementRow) -> None:
    assert list_payments_for_garbled_rows([row], {SALE: WAITING}) == {}


def test_a_row_that_fits_two_sales_has_none() -> None:
    assert list_payments_for_garbled_rows([ROW_BETWEEN], BOTH) == {}


@pytest.mark.parametrize(
    "sale",
    [
        pytest.param(HAD_A_ROW, id="had-a-row"),
        pytest.param(SETTLED, id="settled"),
        pytest.param(NOTED, id="row-before-the-capture"),
    ],
)
@pytest.mark.parametrize("other", [OTHER_WAITING, OTHER_SETTLED], ids=["one-waits", "none-waits"])
def test_a_sale_that_had_its_row_still_counts_as_one_that_fits(
    sale: PaymentCard, other: PaymentCard
) -> None:
    # The provider sent the row of SALE twice, the second time garbled.
    assert list_payments_for_garbled_rows([ROW_BETWEEN], {SALE: sale, OTHER_SALE: other}) == {}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(OTHER_WAITING, id="waiting"),
        pytest.param(OTHER_SETTLED, id="settled"),
        pytest.param(OTHER_CAPTURED_LATE, id="row-before-the-capture"),
    ],
)
@pytest.mark.parametrize(
    "capture",
    [
        pytest.param(replace(OTHER_CAPTURE, amount_minor=2000), id="amount"),
        pytest.param(replace(OTHER_CAPTURE, currency="EUR"), id="currency"),
        pytest.param(replace(OTHER_CAPTURE, expected_fee_minor=40), id="fee"),
    ],
)
def test_a_similar_sale_with_other_terms_is_no_second_one(
    other: PaymentCard, capture: PaymentCapturedEvent
) -> None:
    cards = {SALE: WAITING, OTHER_SALE: replace(other, capture=capture)}

    assert list_payments_for_garbled_rows([ROW_BETWEEN], cards) == {ROW_BETWEEN.evidence: SALE}


def test_a_similar_reference_that_nothing_is_known_of_is_no_second_sale() -> None:
    cards = {SALE: WAITING, OTHER_SALE: PaymentCard(OTHER_SALE)}

    assert list_payments_for_garbled_rows([ROW_BETWEEN], cards) == {ROW_BETWEEN.evidence: SALE}


@pytest.mark.parametrize(
    "ref", [pytest.param(SALE, id="valid"), pytest.param("ORDER 77", id="other-form")]
)
def test_a_row_without_a_garbled_reference_has_no_sale(ref: str) -> None:
    assert list_payments_for_garbled_rows([replace(ROW, payment_ref=ref)], BOTH) == {}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(replace(ROW, event_id="r2"), id="same-text"),
        pytest.param(replace(ROW, window_id="w3"), id="same-event-id-in-another-window"),
        pytest.param(replace(ROW, event_id="r2", payment_ref="PAY-0000000001-59"), id="other-text"),
    ],
)
def test_two_rows_that_fit_one_sale_have_none(other: SettlementRow) -> None:
    assert list_payments_for_garbled_rows([ROW, other], BOTH) == {}


def test_a_row_that_fits_a_second_sale_too_still_counts_for_the_first() -> None:
    assert list_payments_for_garbled_rows([ROW], BOTH) == {ROW.evidence: SALE}
    assert list_payments_for_garbled_rows([ROW_BETWEEN, ROW], BOTH) == {}
    assert list_payments_for_garbled_rows([ROW, ROW_BETWEEN], BOTH) == {}


def test_a_row_for_the_same_sale_that_does_not_fit_it_does_not_count() -> None:
    wrong = replace(ROW, event_id="r2", fee_minor=40, net_minor=960)

    assert list_payments_for_garbled_rows([ROW, wrong], BOTH) == {ROW.evidence: SALE}


def test_a_row_that_comes_twice_counts_once() -> None:
    assert list_payments_for_garbled_rows([ROW, replace(ROW)], BOTH) == {ROW.evidence: SALE}


def test_each_row_has_its_own_sale() -> None:
    other = replace(ROW, event_id="r2", payment_ref="PAY-0000000002-93")

    assert list_payments_for_garbled_rows([ROW, other], BOTH) == {
        ROW.evidence: SALE,
        other.evidence: OTHER_SALE,
    }


def test_the_result_is_sorted_whatever_the_order_of_the_rows() -> None:
    # With an amount for each sale, so that a row fits no other.
    numbers = range(1, 10)
    cards, rows = {}, []
    for number in numbers:
        ref, amount = make_ref(number), 1000 + number
        capture = replace(CAPTURE, payment_ref=ref, amount_minor=amount)
        cards[ref] = replace(WAITING, payment_ref=ref, capture=capture)
        garbled = f"{ref[:4]}9{ref[5:]}"
        rows.append(SettlementRow(f"r{number}", "w2", garbled, amount, 30, amount - 30, "USD"))

    expected = [(Evidence("w2", f"r{number}"), make_ref(number)) for number in numbers]
    assert list(list_payments_for_garbled_rows(rows, cards).items()) == expected
    assert list(list_payments_for_garbled_rows(reversed(rows), cards).items()) == expected
