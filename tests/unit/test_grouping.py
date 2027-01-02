import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from itertools import product
from string import ascii_uppercase

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.exception_group import (
    MAX_CURRENCIES,
    MAX_FORMULAS,
    CaseMember,
    CaseSubject,
    CaseTotals,
    ExceptionFinding,
    ExceptionGroup,
    FeePattern,
    FeePatternPrice,
    group_exceptions,
)
from domain.models.fee_formula import FeeFormula
from domain.models.payment_match import ExceptionReason, ReconciliationException
from domain.models.payment_ref import make_ref

DAY = date(2027, 1, 5)
NEW = FeeFormula(310, 30)
USUAL = FeeFormula(290, 30)
# Widely varying, so that only one formula explains the fees for them.
AMOUNTS = random.Random(1).sample(range(1_000, 300_000), 5_000)


def finding(
    reason: ExceptionReason,
    capture: PaymentCapturedEvent | None,
    row: SettlementRow | None,
    *,
    settled: bool = False,
    payment_ref: str | None = None,
) -> ExceptionFinding:
    exception = ReconciliationException(
        "w5", reason, tuple(e.evidence for e in (capture, row) if e)
    )
    return ExceptionFinding(exception.exception_id, exception, capture, row, settled, payment_ref)


def capture(
    number: int, amount: int, expected_fee: int, currency: str = "EUR"
) -> PaymentCapturedEvent:
    return PaymentCapturedEvent(
        f"c{number}", "w5", make_ref(number), amount, currency, expected_fee
    )


def row(number: int, gross: int, fee: int, currency: str = "EUR") -> SettlementRow:
    return SettlementRow(f"r{number}", "w5", make_ref(number), gross, fee, gross - fee, currency)


def fee_finding(
    number: int, amount: int, charged: int, expected: int, currency: str = "EUR"
) -> ExceptionFinding:
    return finding(
        ExceptionReason.FEE_MISMATCH,
        capture(number, amount, expected, currency),
        row(number, amount, charged, currency),
    )


def fee_findings(
    charged: FeeFormula,
    count: int,
    *,
    start: int = 0,
    expected: FeeFormula = USUAL,
    currency: str = "EUR",
) -> list[ExceptionFinding]:
    """`start` keeps the sales of two calls apart."""
    return [
        fee_finding(
            number,
            AMOUNTS[number],
            charged.calculate_fee(AMOUNTS[number]),
            expected.calculate_fee(AMOUNTS[number]),
            currency,
        )
        for number in range(start, start + count)
    ]


def single_price(count: int) -> list[ExceptionFinding]:
    return [fee_finding(number, 10_000, 340, 320) for number in range(count)]


def groups_of(findings: Sequence[ExceptionFinding], *known: FeePattern) -> list[ExceptionGroup]:
    return group_exceptions("w5", DAY, findings, {"EUR": known})


def ids(findings: Sequence[ExceptionFinding]) -> list[str]:
    return sorted(found.exception_id for found in findings)


def member_ids(found: ExceptionGroup) -> list[str]:
    return [member.exception_id for member in found.members]


def test_the_example_of_the_design() -> None:
    findings = fee_findings(NEW, 400)

    [found] = group_exceptions("w5", DAY, findings, known={})

    assert found.subject == CaseSubject(
        "w5", DAY, ExceptionReason.FEE_MISMATCH, "EUR", FeePattern(NEW, USUAL)
    )
    assert member_ids(found) == ids(findings)
    assert len(found.members) == 400
    sold = sum(AMOUNTS[:400])
    assert found.totals == (
        CaseTotals(
            currency="EUR",
            payments=400,
            sold_minor=sold,
            claimed_minor=sold,
            charged_minor=sum(map(NEW.calculate_fee, AMOUNTS[:400])),
            expected_minor=sum(map(USUAL.calculate_fee, AMOUNTS[:400])),
        ),
    )


def test_one_price_shows_itself_and_no_formula() -> None:
    [found] = groups_of(single_price(400))

    assert found.subject.fee == FeePattern(None, None, (FeePatternPrice(400, 10_000, 340, 320),))
    assert found.totals == (CaseTotals("EUR", 400, 4_000_000, 4_000_000, 136_000, 128_000),)


def test_the_ten_most_frequent_prices_are_shown() -> None:
    # One price, as that has no name, with 12 different fees in our books.
    counts = {300 + step: 20 + step for step in range(12)} | {300: 25}
    numbers = iter(range(1_000))
    findings = [
        fee_finding(next(numbers), 10_000, 340, expected)
        for expected, count in counts.items()
        for _ in range(count)
    ]

    [found] = groups_of(findings[::-1])

    assert found.subject.fee is not None
    lines = [(line.expected_minor, line.sales) for line in found.subject.fee.prices]
    # With equal counts the lower fee comes first. Left out are 301 and 302, the least frequent.
    assert lines == [
        *((expected, 20 + expected - 300) for expected in range(311, 305, -1)),
        (300, 25),
        (305, 25),
        (304, 24),
        (303, 23),
    ]


def test_expected_fees_that_no_formula_explains_as_a_whole_have_none() -> None:
    findings = fee_findings(NEW, 40) + fee_findings(NEW, 1, start=40, expected=FeeFormula(0, 9))

    [found] = groups_of(findings)

    assert found.subject.fee == FeePattern(NEW, None)


def test_each_formula_and_what_fits_none_is_a_group() -> None:
    other = FeeFormula(100, 5)
    higher = fee_findings(NEW, 40)
    lower = fee_findings(other, 30, start=40)
    random_fees = [fee_finding(n, AMOUNTS[n], 7 * n, 0) for n in range(70, 79)]

    found = groups_of(random_fees + higher + lower)

    assert [(one.subject.fee, member_ids(one)) for one in found] == [
        (FeePattern(other, USUAL), ids(lower)),
        (FeePattern(NEW, USUAL), ids(higher)),
        (None, ids(random_fees)),
    ]


def test_each_currency_is_searched_by_itself() -> None:
    euros = fee_findings(NEW, 20)
    dollars = fee_findings(NEW, 9, start=20, currency="USD")  # too few for a formula

    found = groups_of(euros + dollars)

    assert [(one.subject.currency, one.subject.fee, len(one.members)) for one in found] == [
        ("EUR", FeePattern(NEW, USUAL), 20),
        ("USD", None, 9),
    ]


def test_groups_are_sorted_by_reason_currency_and_formula() -> None:
    lower = FeeFormula(100, 5)
    runs = [
        [finding(ExceptionReason.AMOUNT_MISMATCH, None, row(500, 1_000, 61))],
        fee_findings(lower, 40),
        fee_findings(NEW, 100, start=40),
        [fee_finding(number, 10_000, 777, 320) for number in range(200, 230)],  # no single formula
        [replace(one, settled=True) for one in fee_findings(NEW, 2, start=300)],  # no pattern
        fee_findings(lower, 20, start=400, currency="USD"),
    ]
    # IDs that count down, so that they cannot be what sorts the groups.
    findings = [
        replace(one, exception_id=f"{9 - place}-{one.exception_id}")
        for place, run in enumerate(runs)
        for one in run
    ]

    found = groups_of(findings[::-1])

    assert [len(one.members) for one in found] == [len(run) for run in runs]
    for one in found:
        assert member_ids(one) == sorted(member_ids(one))


def test_one_more_exception_joins_a_formula_that_is_known() -> None:
    known = FeePattern(NEW, None)  # kept as it is, although one could be found now
    one = fee_findings(NEW, 1)

    [found] = groups_of(one, known)
    assert found.subject.fee == known
    assert member_ids(found) == ids(one)

    # Two cases of the window can have the same formula. The first one counts.
    [found] = groups_of(fee_findings(NEW, 30), known, FeePattern(NEW, USUAL))
    assert found.subject.fee == known

    dollars = fee_findings(NEW, 1, currency="USD")  # the known one is for EUR
    [found] = groups_of(dollars, known)
    assert found.subject.fee is None


def test_a_known_pattern_without_a_formula_changes_nothing() -> None:
    unnamed = FeePattern(None, None, (FeePatternPrice(400, 10_000, 340, 320),))

    assert groups_of(single_price(400), unnamed) == groups_of(single_price(400))
    assert groups_of(single_price(9), unnamed) == groups_of(single_price(9))


def test_a_known_formula_comes_before_one_that_explains_more() -> None:
    # At 100.00 both give 3.40. Searching would give all of these to one formula.
    known = FeePattern(FeeFormula(250, 90), USUAL)
    shared = fee_finding(50, 10_000, 340, 320)

    found = groups_of([*fee_findings(NEW, 20), shared], known)

    assert [(one.subject.fee, len(one.members)) for one in found] == [
        (known, 1),
        (FeePattern(NEW, USUAL), 20),
    ]


FREE = FeeFormula(0, 0)
SMALL = FeeFormula(0, 30)


def small_sale(amount: int, charged: int) -> ExceptionFinding:
    return fee_finding(1, amount, charged, 10)


@pytest.mark.parametrize(
    ("settleable", "formula"),
    [
        pytest.param(small_sale(1_000, 61), NEW, id="usual"),
        pytest.param(small_sale(1_000, 0), FREE, id="no-fee"),
        pytest.param(small_sale(30, 30), SMALL, id="all-of-it"),
    ],
)
def test_what_can_be_settled_joins_its_formula(
    settleable: ExceptionFinding, formula: FeeFormula
) -> None:
    known = FeePattern(formula, None)

    [found] = groups_of([settleable], known)

    assert found.subject.fee == known


@pytest.mark.parametrize(
    ("stuck", "formula"),
    [
        pytest.param(replace(small_sale(1_000, 61), settled=True), NEW, id="settled-by-now"),
        pytest.param(small_sale(29, 30), SMALL, id="above-the-gross-amount"),
        pytest.param(small_sale(1_000, -1), FeeFormula(0, -1), id="below-0"),
        pytest.param(
            finding(
                ExceptionReason.FEE_MISMATCH,
                capture(1, 1_000, 59),
                replace(row(1, 1_000, 61), net_minor=900),
            ),
            NEW,
            id="does-not-add-up",
        ),
        pytest.param(
            finding(ExceptionReason.FEE_MISMATCH, None, row(1, 1_000, 61)), NEW, id="no-capture"
        ),
        pytest.param(
            finding(ExceptionReason.FEE_MISMATCH, capture(1, 1_000, 59), None), NEW, id="no-row"
        ),
    ],
)
def test_what_cannot_be_settled_has_no_pattern(
    stuck: ExceptionFinding, formula: FeeFormula
) -> None:
    # Although the formula is known, and would fit.
    [found] = groups_of([stuck], FeePattern(formula, None))

    assert found.subject == CaseSubject("w5", DAY, ExceptionReason.FEE_MISMATCH, "EUR")
    assert len(found.members) == 1


def test_settled_sales_do_not_help_to_find_a_formula() -> None:
    findings = fee_findings(NEW, 9)
    settled = [replace(one, settled=True) for one in fee_findings(NEW, 20, start=9)]

    [found] = groups_of(findings + settled)

    assert found.subject.fee is None
    assert len(found.members) == 29


# Fees that grow from one to the next for every amount, so that no sale fits two of them.
FORMULAS = [FeeFormula(100 + 40 * step, 10 * step) for step in range(MAX_FORMULAS + 2)]
# Each has at least a fifth of what is left once the larger ones are found.
SIZES = [round(10 * 1.4**step) for step in range(MAX_FORMULAS + 1)]


def many_formulas() -> list[ExceptionFinding]:
    """One more than are kept, the one with the fewest sales first."""
    findings: list[ExceptionFinding] = []
    for formula, size in zip(FORMULAS, SIZES, strict=False):
        findings += fee_findings(formula, size, start=len(findings), expected=FeeFormula(0, 1))
    return findings


def test_ten_formulas_are_kept_and_the_rest_has_none() -> None:
    found = groups_of(many_formulas())

    assert sorted(len(one.members) for one in found if one.subject.fee) == SIZES[1:]
    assert [len(one.members) for one in found if one.subject.fee is None] == [SIZES[0]]


@pytest.mark.parametrize(
    ("known", "searched"),
    [
        pytest.param(FORMULAS[:9], 1, id="one-more-is-searched"),
        pytest.param(FORMULAS[:10], 0, id="none-is-searched"),
        pytest.param(FORMULAS[:12], 0, id="more-than-ten-stay-usable"),
        pytest.param(FORMULAS[:9] * 3, 1, id="a-formula-of-several-cases-counts-once"),
    ],
)
def test_known_formulas_count_towards_the_ten(known: list[FeeFormula], searched: int) -> None:
    patterns = [FeePattern(formula, None) for formula in known]
    # One sale for each known formula, and two groups that could each have a formula of their own.
    for_known = [
        fee_findings(formula, 1, start=number)[0]
        for number, formula in enumerate(sorted(set(known)))
    ]
    large = fee_findings(FeeFormula(900, 500), 30, start=100)
    small = fee_findings(FeeFormula(950, 900), 20, start=200)

    found = groups_of(for_known + large + small, *patterns)

    names = {pattern.charged for pattern in patterns}
    joined = [one for one in found if one.subject.fee and one.subject.fee.charged in names]
    assert [len(one.members) for one in joined] == [1] * len(names)
    others = [len(one.members) for one in found if one not in joined]
    assert others == ([30, 20] if searched else [50])


def test_garbled_references_with_and_without_a_sale_are_apart() -> None:
    rows = [row(number, 1_000, 59) for number in range(4)]
    reason = ExceptionReason.GARBLED_REFERENCE
    with_sale = [finding(reason, None, one, payment_ref=make_ref(77)) for one in rows[:2]]
    without = [finding(reason, None, one) for one in rows[2:]]

    found = groups_of([*without, *with_sale])

    assert [(one.subject, one.members) for one in found] == [
        (
            CaseSubject("w5", DAY, reason, sale_found=True),
            tuple(CaseMember(exception_id, make_ref(77)) for exception_id in ids(with_sale)),
        ),
        (CaseSubject("w5", DAY, reason), tuple(CaseMember(one) for one in ids(without))),
    ]


OTHER_REASONS = sorted(
    set(ExceptionReason) - {ExceptionReason.FEE_MISMATCH, ExceptionReason.GARBLED_REFERENCE}
)


def test_a_garbled_reference_whose_sale_is_settled_by_now_has_no_sale() -> None:
    reason = ExceptionReason.GARBLED_REFERENCE
    settled = finding(reason, None, row(1, 1_000, 59), settled=True, payment_ref=make_ref(77))

    [found] = groups_of([settled])

    assert found.subject == CaseSubject("w5", DAY, reason)
    assert found.members == (CaseMember(settled.exception_id),)


def test_any_other_reason_is_one_group() -> None:
    findings = [
        finding(reason, capture(number, 1_000, 59, currency), row(number, 1_000, 61, "GBP"))
        for number, (reason, currency) in enumerate(product(OTHER_REASONS, ["EUR", "USD"]))
    ]

    found = groups_of(findings[::-1])

    assert [one.subject for one in found] == [CaseSubject("w5", DAY, one) for one in OTHER_REASONS]
    assert [member_ids(one) for one in found] == [
        ids(findings[2 * number : 2 * number + 2]) for number in range(len(OTHER_REASONS))
    ]


def test_a_member_has_the_id_that_it_was_found_by() -> None:
    # An exception with many pieces of evidence is read cut, and then computes another ID.
    one = replace(fee_finding(1, 1_000, 61, 59), exception_id="w5:fee_mismatch:as-stored")

    [found] = groups_of([one])

    assert member_ids(found) == ["w5:fee_mismatch:as-stored"]


def test_an_exception_of_another_window_is_refused() -> None:
    with pytest.raises(ValueError, match="w5"):
        group_exceptions("w6", DAY, single_price(1), known={})


def test_nothing_gives_no_groups() -> None:
    assert group_exceptions("w5", DAY, [], known={"EUR": [FeePattern(NEW, USUAL)]}) == []


def totals_of(
    reason: ExceptionReason, *facts: tuple[PaymentCapturedEvent | None, SettlementRow | None]
) -> tuple[CaseTotals, ...]:
    [found] = groups_of([finding(reason, *one) for one in facts])
    return found.totals


def test_a_sale_counts_in_its_currency_and_a_claim_in_its_own() -> None:
    assert totals_of(
        ExceptionReason.CURRENCY_MISMATCH,
        (capture(1, 1_000, 59, "EUR"), row(1, 1_100, 61, "USD")),
        (capture(2, 2_000, 88, "EUR"), row(2, 2_200, 90, "USD")),
        (capture(3, 4_000, 99, "USD"), row(3, 4_400, 95, "GBP")),
    ) == (
        CaseTotals("USD", 3, 4_000, 3_300, 151, 99),
        CaseTotals("EUR", 2, 3_000, 0, 0, 147),
        CaseTotals("GBP", 1, 0, 4_400, 95, 0),
    )


def test_what_is_missing_adds_nothing() -> None:
    assert totals_of(
        ExceptionReason.DUPLICATE_ROW,
        (capture(1, 1_000, 59), None),
        (None, row(2, 2_000, 88)),
        (capture(3, 4_000, 99), row(3, 4_000, 100)),
        (None, None),
    ) == (CaseTotals("EUR", 3, 5_000, 6_000, 188, 158),)


def test_a_sale_that_several_exceptions_name_adds_up_once() -> None:
    # Three equal rows for one sale give two exceptions, one for each row too many.
    sale = capture(1, 1_000, 59)
    second, third = (replace(row(1, 1_000, 59), event_id=event_id) for event_id in ("r2", "r3"))

    assert totals_of(ExceptionReason.DUPLICATE_ROW, (sale, second), (sale, third)) == (
        CaseTotals("EUR", 2, 1_000, 2_000, 118, 59),
    )


def test_totals_are_kept_for_the_currencies_with_the_most_payments() -> None:
    codes = ["".join(letters) for letters in product(ascii_uppercase, repeat=3)]
    currencies = [*codes[: MAX_CURRENCIES + 20], "ZZZ", "ZZZ"]
    findings = [
        finding(ExceptionReason.MISSING_IN_LEDGER, None, row(number, 1_000, 59, currency))
        for number, currency in enumerate(currencies)
    ]

    [found] = groups_of(findings[::-1])

    assert [(one.currency, one.payments) for one in found.totals] == [
        ("ZZZ", 2),
        *((currency, 1) for currency in codes[: MAX_CURRENCIES - 1]),
    ]
    assert len(found.members) == len(currencies)


# Reasons with more than one group, so they come up more often.
_DIVIDED = [ExceptionReason.FEE_MISMATCH, ExceptionReason.GARBLED_REFERENCE]


@st.composite
def _findings(draw: st.DrawFn) -> list[ExceptionFinding]:
    """Some runs of similar exceptions, a few of them long enough for a fee formula."""
    runs = draw(
        st.lists(
            st.tuples(
                st.sampled_from([NEW, FeeFormula(100, 5), None]),
                st.sampled_from(["EUR", "USD"]),
                st.sampled_from([*ExceptionReason, *_DIVIDED * 3]),
                st.integers(1, 25),
                st.booleans(),  # one price, or widely varying ones
                st.sampled_from([False, False, True]),  # settled by now
                st.booleans(),  # has a sale, if the reference is garbled
            ),
            max_size=5,
        )
    )
    findings: list[ExceptionFinding] = []
    for formula, currency, reason, count, one_price, settled, has_sale in runs:
        for number in range(len(findings), len(findings) + count):
            amount = 10_000 if one_price else AMOUNTS[number]
            fee = formula.calculate_fee(amount) if formula else draw(st.integers(-5, 60))
            sale = capture(number, amount, USUAL.calculate_fee(amount), currency)
            claim = row(number, amount, fee, currency)
            if reason is ExceptionReason.GARBLED_REFERENCE:
                found_sale = make_ref(number + 1) if has_sale else None
                findings.append(
                    finding(reason, None, claim, settled=settled, payment_ref=found_sale)
                )
            else:
                findings.append(finding(reason, sale, claim, settled=settled))
    return findings


@given(_findings(), st.booleans(), st.randoms(use_true_random=False))
def test_the_order_changes_nothing_and_every_finding_is_in_one_group(
    findings: list[ExceptionFinding], is_known: bool, rng: random.Random
) -> None:
    known = [FeePattern(NEW, USUAL)] if is_known else []
    shuffled = findings.copy()
    rng.shuffle(shuffled)

    found = groups_of(findings, *known)

    assert groups_of(shuffled, *known) == found
    assert Counter(chained for one in found for chained in member_ids(one)) == Counter(
        ids(findings)
    )
    assert len({one.subject for one in found}) == len(found)
    assert all(one.members for one in found)

    settled = {one.exception_id for one in findings if one.settled}
    for one in found:
        # Only what an approval could settle has a pattern or a sale.
        if one.subject.fee or one.subject.sale_found:
            assert settled.isdisjoint(member_ids(one))
        assert {member.payment_ref is not None for member in one.members} == {
            one.subject.sale_found
        }
