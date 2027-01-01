from dataclasses import replace
from datetime import date

import pytest

from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.garbled import fits, sales_of
from domain.payments import Awaiting, Card
from domain.refs import make_ref

SALE = make_ref(1)  # PAY-0000000001-95
OTHER_SALE = make_ref(2)  # PAY-0000000002-92
GARBLED = "PAY-0000000001-96"  # similar to SALE alone
BETWEEN = "PAY-0000000001-92"  # similar to both

CAPTURE = PaymentCaptured("c1", "w1", SALE, 1000, "USD", 30)
WAITING = Card(SALE, 1, CAPTURE, date(2027, 1, 1), "CAPTURED", Awaiting.WAITING)
OVERDUE = replace(WAITING, revision=2, awaiting=Awaiting.OVERDUE)
HAD_A_ROW = replace(WAITING, revision=2, awaiting=None)
SETTLED = replace(HAD_A_ROW, status="SETTLED", settled_by=Evidence("w1", "r9"))
UNKNOWN = Card(SALE)
NOTED = Card(SALE, revision=1, noted_windows=frozenset({"w1"}))

OTHER_CAPTURE = replace(CAPTURE, event_id="c2", payment_ref=OTHER_SALE)
OTHER_WAITING = replace(WAITING, payment_ref=OTHER_SALE, capture=OTHER_CAPTURE)
BOTH = {SALE: WAITING, OTHER_SALE: OTHER_WAITING}

ROW = SettlementRow("r1", "w2", GARBLED, 1000, 30, 970, "USD")
ROW_BETWEEN = replace(ROW, event_id="r2", payment_ref=BETWEEN)


@pytest.mark.parametrize("card", [WAITING, OVERDUE], ids=["waiting", "overdue"])
def test_the_one_sale_that_fits_is_found(card: Card) -> None:
    assert fits(card, ROW)
    assert sales_of([ROW], {SALE: card}) == {ROW.evidence: SALE}


@pytest.mark.parametrize(
    "card",
    [
        pytest.param(UNKNOWN, id="unknown"),
        pytest.param(NOTED, id="not-captured"),
        pytest.param(HAD_A_ROW, id="had-a-row"),
        pytest.param(SETTLED, id="settled"),
    ],
)
def test_a_sale_that_waits_for_no_row_does_not_fit(card: Card) -> None:
    assert not fits(card, ROW)
    assert sales_of([ROW], {SALE: card}) == {}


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
    assert not fits(WAITING, row)
    assert sales_of([row], {SALE: WAITING}) == {}


def test_a_row_that_fits_two_sales_has_none() -> None:
    assert sales_of([ROW_BETWEEN], BOTH) == {}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(Card(OTHER_SALE), id="unknown"),
        pytest.param(replace(OTHER_WAITING, awaiting=None), id="had-a-row"),
        pytest.param(
            replace(OTHER_WAITING, capture=replace(OTHER_CAPTURE, amount_minor=2000)), id="amount"
        ),
    ],
)
def test_a_similar_sale_that_does_not_fit_is_no_second_one(other: Card) -> None:
    cards = {SALE: WAITING, OTHER_SALE: other}

    assert sales_of([ROW_BETWEEN], cards) == {ROW_BETWEEN.evidence: SALE}


@pytest.mark.parametrize(
    "ref", [pytest.param(SALE, id="valid"), pytest.param("ORDER 77", id="other-form")]
)
def test_a_row_without_a_garbled_reference_has_no_sale(ref: str) -> None:
    assert sales_of([replace(ROW, payment_ref=ref)], BOTH) == {}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(replace(ROW, event_id="r2"), id="same-text"),
        pytest.param(replace(ROW, window_id="w3"), id="same-event-id-in-another-window"),
        pytest.param(replace(ROW, event_id="r2", payment_ref="PAY-0000000001-59"), id="other-text"),
    ],
)
def test_two_rows_that_fit_one_sale_have_none(other: SettlementRow) -> None:
    assert sales_of([ROW, other], BOTH) == {}


def test_a_row_that_fits_a_second_sale_too_still_counts_for_the_first() -> None:
    assert sales_of([ROW], BOTH) == {ROW.evidence: SALE}
    assert sales_of([ROW_BETWEEN, ROW], BOTH) == {}
    assert sales_of([ROW, ROW_BETWEEN], BOTH) == {}


def test_a_row_for_the_same_sale_that_does_not_fit_it_does_not_count() -> None:
    wrong = replace(ROW, event_id="r2", fee_minor=40, net_minor=960)

    assert sales_of([ROW, wrong], BOTH) == {ROW.evidence: SALE}


def test_a_row_that_comes_twice_counts_once() -> None:
    assert sales_of([ROW, replace(ROW)], BOTH) == {ROW.evidence: SALE}


def test_each_row_has_its_own_sale() -> None:
    other = replace(ROW, event_id="r2", payment_ref="PAY-0000000002-93")

    assert sales_of([ROW, other], BOTH) == {ROW.evidence: SALE, other.evidence: OTHER_SALE}
