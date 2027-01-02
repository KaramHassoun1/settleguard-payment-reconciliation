import random
import time
from collections import Counter
from collections.abc import Iterable

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.fee_formula import (
    MAX_SEARCHED,
    MIN_ROWS,
    MIN_SHARE,
    FeeCharge,
    FeeFormula,
    FeeFormulaFit,
    find_fit,
)

NEW = FeeFormula(310, 30)
OTHER = FeeFormula(250, 10)
AMOUNTS = random.Random(1).sample(range(10_000, 300_000), 20_000)


def charges(formula: FeeFormula, amounts: Iterable[int]) -> Counter[FeeCharge]:
    return Counter(FeeCharge(amount, formula.calculate_fee(amount)) for amount in amounts)


def random_errors(count: int) -> Counter[FeeCharge]:
    """Fees that follow no formula, for amounts from the end of the list."""
    rng = random.Random(2)
    amounts = AMOUNTS[len(AMOUNTS) - count :]
    return Counter(FeeCharge(amount, rng.randint(0, amount // 10)) for amount in amounts)


def explained(formula: FeeFormula, rows: Iterable[FeeCharge]) -> frozenset[FeeCharge]:
    return frozenset(c for c in rows if formula.calculate_fee(c.amount_minor) == c.fee_minor)


@pytest.mark.parametrize(
    ("amount", "fee"), [(10_000, 340), (9_999, 339), (99, 33), (10**15 + 99, 31 * 10**12 + 33)]
)
def test_a_fee_is_exact_and_rounded_down(amount: int, fee: int) -> None:
    assert NEW.calculate_fee(amount) == fee


def test_a_formula_is_found_among_random_errors() -> None:
    rows = charges(NEW, AMOUNTS[:20])

    assert find_fit(rows + random_errors(80)) == FeeFormulaFit(
        frozenset(rows), NEW
    )  # exactly a fifth


@pytest.mark.parametrize(
    ("fitting", "others"),
    [
        pytest.param(0, 0, id="no-rows"),
        pytest.param(9, 0, id="fewer-than-10"),
        pytest.param(19, 81, id="less-than-a-fifth"),
    ],
)
def test_too_few_rows_give_no_formula(fitting: int, others: int) -> None:
    assert find_fit(charges(NEW, AMOUNTS[:fitting]) + random_errors(others)) is None


@pytest.mark.parametrize(
    "amounts",
    [
        pytest.param([10_000] * 400, id="one-price-fits-341"),
        pytest.param([100, 200] * 200, id="two-prices-fit-100"),
    ],
)
def test_sales_that_fit_several_formulas_name_none(amounts: list[int]) -> None:
    rows = charges(NEW, amounts)

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), None)


@pytest.mark.parametrize("first", [OTHER, FeeFormula(310, 10)], ids=["percentage", "fixed-part"])
def test_two_formulas_for_different_sales_are_told_apart(first: FeeFormula) -> None:
    # Both explain 50 sales, so the lower percentage comes first, or the lower fixed part.
    lower = charges(first, AMOUNTS[30:80])
    higher = charges(NEW, AMOUNTS[:30] + AMOUNTS[80:100])

    assert find_fit(higher + lower) == FeeFormulaFit(frozenset(lower), first)
    assert find_fit(higher) == FeeFormulaFit(frozenset(higher), NEW)


def test_equal_counts_leave_a_name_if_the_sales_differ() -> None:
    # Both formulas give 3.40 for a sale of 100.00, and each explains 20 sales of its own.
    lower = charges(FeeFormula(250, 90), [10_000, *AMOUNTS[:20]])
    higher = charges(NEW, [10_000, *AMOUNTS[20:40]])

    assert find_fit(lower | higher) == FeeFormulaFit(frozenset(lower), FeeFormula(250, 90))


@pytest.mark.parametrize("others", [1, 10])
def test_random_errors_give_one_price_no_name(others: int) -> None:
    # The first of the others fits "2.94% + 0.46", so that explains one more row than the rest do.
    price = charges(NEW, [10_000] * 400)
    chance = charges(FeeFormula(294, 46), [5_723])

    assert find_fit(price + chance + random_errors(others - 1)) == FeeFormulaFit(
        frozenset(price), None
    )


def test_sales_without_a_name_do_not_take_those_of_another_formula_along() -> None:
    price = charges(NEW, [10_000] * 400)
    others = charges(OTHER, AMOUNTS[:300])

    assert find_fit(price + others) == FeeFormulaFit(frozenset(price), None)
    assert find_fit(others) == FeeFormulaFit(frozenset(others), OTHER)


@pytest.mark.parametrize(("dearest", "formula"), [(200, None), (500, NEW)])
def test_low_prices_stay_together_and_the_lowest_have_no_name(
    dearest: int, formula: FeeFormula | None
) -> None:
    # Few of these fees change if the percentage does by 0.01. Up to 5.00 enough of them do to tell
    # the formulas apart, and up to 2.00 too few.
    rows = charges(NEW, random.Random(4).choices(range(100, dearest + 1), k=400))

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), formula)


def test_two_fees_that_are_nearly_the_same_at_low_prices_name_none() -> None:
    # "3.05% + 0.30" explains most sales of both, but it is the fee of neither.
    rng = random.Random(5)
    rows = charges(NEW, rng.choices(range(100, 501), k=400))
    rows += charges(FeeFormula(300, 30), rng.choices(range(100, 501), k=300))

    fit = find_fit(rows)

    assert fit is not None
    assert fit.formula is None


@pytest.mark.parametrize("others", [9, 60])
def test_a_few_sales_at_other_prices_name_the_fee_of_a_frequent_one(others: int) -> None:
    amounts = random.Random(0).sample(range(500, 30_000), others)
    rows = charges(NEW, [10_000] * 400 + amounts)

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), NEW)


@pytest.mark.parametrize(
    ("others", "errors", "is_named"),
    [
        pytest.param(4, 0, True, id="four"),
        pytest.param(3, 0, False, id="three"),
        pytest.param(4, 4, True, id="half"),
        pytest.param(4, 5, False, id="less-than-half"),
    ],
)
def test_four_other_sales_and_half_of_them_are_needed(
    others: int, errors: int, is_named: bool
) -> None:
    price = charges(NEW, [10_000] * 400)
    same_fee = price + charges(NEW, AMOUNTS[:others])
    unexplained = Counter(FeeCharge(amount, -1) for amount in AMOUNTS[others : others + errors])

    expected = (
        FeeFormulaFit(frozenset(same_fee), NEW)
        if is_named
        else FeeFormulaFit(frozenset(price), None)
    )
    assert find_fit(same_fee + unexplained) == expected


def test_many_sales_at_a_single_other_price_do_not_decide() -> None:
    # "2.1% + 1.30" explains both prices, as two points always fit a line. But the fees are two.
    price = charges(NEW, [10_000] * 400)
    other_fee = charges(OTHER, [30_000] * 20)
    same_fee = charges(NEW, AMOUNTS[:4])

    assert find_fit(price + other_fee) == FeeFormulaFit(frozenset(price), None)
    assert find_fit(price + other_fee + same_fee) == FeeFormulaFit(frozenset(price + same_fee), NEW)


@pytest.mark.parametrize(("shared", "is_named"), [(9, False), (8, True)])
def test_a_formula_with_nine_tenths_of_the_other_sales_stays_close(
    shared: int, is_named: bool
) -> None:
    # "3.09% + 0.31" gives the same fee as NEW at 100.00 and at each price in the list, but not at
    # the ones above 100.00.
    prices = [4_000, 4_100, 4_200, 4_300, 4_400, 4_550, 4_650, 4_750, 4_850][:shared]
    dearer = [20_000, 25_000][: 10 - shared]
    rows = charges(NEW, [10_000] * 400 + prices + dearer)

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), NEW if is_named else None)


def test_other_sales_that_several_formulas_explain_name_none_but_stay() -> None:
    # Of the 341 formulas for the price, the ten from 3.01% to 3.10% explain the other four too.
    rows = charges(NEW, [10_000] * 400 + [9_000, 9_100, 9_200, 9_300])

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), None)


@pytest.mark.parametrize(("frequent", "is_close"), [(90, True), (89, False)])
def test_a_formula_is_close_from_nine_tenths_of_the_rows_on(frequent: int, is_close: bool) -> None:
    # 341 formulas explain the sales of 100.00. Only one of them explains those of 200.00 too.
    price = charges(NEW, [10_000] * frequent)
    both = price + charges(NEW, [20_000] * (100 - frequent))

    assert find_fit(both) == (
        FeeFormulaFit(frozenset(price), None) if is_close else FeeFormulaFit(frozenset(both), NEW)
    )


@pytest.mark.parametrize(("fee", "is_kept"), [(399, True), (400, False)])
def test_a_sale_belongs_to_a_group_without_a_name_from_a_quarter_on(
    fee: int, is_kept: bool
) -> None:
    # Each percentage up to the fee explains the sales of 100.00, which makes 400 or 401 formulas.
    # The 100 below 1% give the same fee for 101.00.
    price = FeeCharge(10_000, fee)
    dearer = FeeCharge(10_100, fee)

    fit = find_fit({price: 400, dearer: 1})

    assert fit == FeeFormulaFit(frozenset([price, dearer] if is_kept else [price]), None)


def test_a_group_without_a_name_can_hold_what_the_best_formula_does_not_explain() -> None:
    # NEW is the best, as only it explains the five sales of 200.00. The 200 formulas below 2% give
    # 3.40 for 100.50 too, and NEW gives 3.41.
    price = FeeCharge(10_000, 340)
    near = FeeCharge(10_050, 340)
    rows = Counter({price: 400, FeeCharge(20_000, NEW.calculate_fee(20_000)): 5, near: 1})

    assert find_fit(rows) == FeeFormulaFit(frozenset([price, near]), None)


def test_a_high_percentage_is_found_although_few_fees_reach_it() -> None:
    high = charges(FeeFormula(900, 0), AMOUNTS[:30])

    assert find_fit(high + charges(OTHER, AMOUNTS[30:55])) == FeeFormulaFit(
        frozenset(high), FeeFormula(900, 0)
    )


def test_a_free_sale_has_a_formula_too() -> None:
    rows = Counter({FeeCharge(amount, 0): 1 for amount in AMOUNTS[:20]})

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), FeeFormula(0, 0))


def test_a_negative_fee_is_never_explained() -> None:
    refunded = Counter({FeeCharge(amount, -5): 1 for amount in AMOUNTS[:20]})
    charged = charges(NEW, AMOUNTS[:20])

    assert find_fit(refunded) is None
    assert find_fit(refunded + charged) == FeeFormulaFit(frozenset(charged), NEW)


def test_percentages_end_at_ten() -> None:
    highest = FeeFormula(1_000, 0)

    fit = find_fit(charges(highest, AMOUNTS[:20]))

    assert fit is not None
    assert fit.formula == highest
    assert find_fit(charges(FeeFormula(1_100, 0), AMOUNTS[:20])) is None


# Few prices and low fees, so that many formulas share some of the sales, and many counts are equal.
_amounts = st.sampled_from([100, 200, 300, 5_000, 10_000, 20_000]) | st.integers(1, 400)
_charges = st.builds(
    lambda amount, formula: FeeCharge(amount, formula.calculate_fee(amount)),
    _amounts,
    st.sampled_from([NEW, OTHER]),
) | st.builds(FeeCharge, _amounts, st.integers(-2, 40))


# In many groups one price is so frequent that the others decide about the name, and four to eight
# sales with the same formula often do. As their prices are close to it, one or more formulas stay.
_one_price = st.builds(
    lambda amounts: charges(NEW, [10_000] * 200 + amounts),
    st.just([]) | st.lists(st.integers(8_000, 12_000), min_size=4, max_size=8, unique=True),
)


@given(
    st.dictionaries(_charges, st.integers(1, 12), max_size=8).map(Counter),
    st.just(Counter[FeeCharge]()) | _one_price,
)
def test_the_search_finds_what_trying_every_formula_finds(
    some: Counter[FeeCharge], one_price: Counter[FeeCharge]
) -> None:
    rows = some + one_price

    assert find_fit(rows) == by_definition(rows)


@pytest.mark.parametrize("seed", range(20))
def test_groups_of_a_shop_get_what_trying_every_formula_gives_them(seed: int) -> None:
    rng = random.Random(seed)
    dearest = rng.choice([200, 500, 2_000, 10_000])
    prices = rng.choices(range(100, dearest), k=rng.choice([1, 1, 3, 20]))
    other_fee = rng.choice([NEW, OTHER, FeeFormula(309, 30)])
    rows = charges(NEW, rng.choices(prices, k=120)) + charges(
        other_fee, rng.choices(range(100, dearest), k=10)
    )
    rows += Counter(FeeCharge(rng.randint(100, dearest), rng.randint(0, 60)) for _ in range(5))

    assert find_fit(rows) == by_definition(rows)


@pytest.mark.parametrize(
    "rows",
    [
        {(250, 36): 10, (383, 40): 10, (60, 31): 1},
        {(2_518, 84): 20, (1_370, 51): 2, (117, 14): 1},
        {(274, 37): 2, (33, 30): 1, (328, 39): 20},
        {(103, 12): 10, (100, 11): 1, (7, 10): 1},
    ],
)
def test_rounding_is_exact_where_it_decides(rows: dict[tuple[int, int], int]) -> None:
    # In each group, leaving out some formulas that rounding just allows changes the result.
    counts = Counter({FeeCharge(*charge): count for charge, count in rows.items()})

    assert find_fit(counts) == by_definition(counts)


def by_definition(rows: Counter[FeeCharge]) -> FeeFormulaFit | None:
    formulas = {
        FeeFormula(basis_points, fixed)
        for basis_points in range(1_001)
        for amount, fee in rows
        if (fixed := fee - amount * basis_points // 10_000) >= 0
    }
    fits = {formula: explained(formula, rows) for formula in formulas}

    def count(charges: Iterable[FeeCharge]) -> int:
        return sum(rows[charge] for charge in charges)

    best = min(formulas, key=lambda formula: (-count(fits[formula]), formula), default=None)
    if best is None:
        return None
    own = fits[best]
    if count(own) < MIN_ROWS or count(own) * MIN_SHARE < rows.total():
        return None
    close = [f for f, fit in fits.items() if count(fit & own) * 10 >= count(own) * 9]
    if close == [best]:
        return FeeFormulaFit(own, best)

    def group(formulas: list[FeeFormula]) -> frozenset[FeeCharge]:
        explained_by = Counter(charge for formula in formulas for charge in fits[formula])
        return frozenset(c for c in rows if explained_by[c] * 4 >= len(formulas))

    differing = {c for c in rows if not all(c in fits[formula] for formula in close)}
    explains = {formula: len(fits[formula] & differing) for formula in close}
    most = max(explains.values())
    if most >= 4 and most * 2 >= len(differing):
        close = [formula for formula in close if explains[formula] * 10 >= most * 9]
    return FeeFormulaFit(group(close), close[0] if len(close) == 1 else None)


@pytest.mark.parametrize("count", [200, MAX_SEARCHED + 1_000])
def test_the_order_of_the_rows_changes_nothing(count: int) -> None:
    # Half the sales for each formula, so that the rule for equal counts decides in the small group.
    half = count // 2
    rows = charges(NEW, AMOUNTS[:half]) + charges(OTHER, AMOUNTS[half:count])
    shuffled = list(rows.items())
    random.Random(3).shuffle(shuffled)

    assert find_fit(rows) is not None
    assert find_fit(dict(shuffled)) == find_fit(rows)


def test_a_large_group_is_searched_in_part_and_counted_in_full() -> None:
    # At 10%, every percentage is tried on every charge that is searched. On all of them that takes
    # about 12 seconds on a laptop, which is more than the limit below.
    highest = FeeFormula(1_000, 30)
    rows = charges(highest, range(10_000, 210_000))

    started = time.process_time()  # of this process alone, as other tests run at the same time
    fit = find_fit(rows)
    seconds = time.process_time() - started

    assert fit == FeeFormulaFit(frozenset(rows), highest)
    assert len(fit.charges) == 200_000
    assert seconds < 8


# More different charges than are searched, so every n-th row is taken, sorted by amount.
MANY_AMOUNTS = range(10_000, 10_000 + 2 * MAX_SEARCHED + 1)


def test_a_frequent_price_is_found_among_many_different_charges() -> None:
    # It is one charge of 10,003, but a third of the rows. Every third charge would leave it out.
    price = charges(NEW, [200] * MAX_SEARCHED)
    others = Counter(FeeCharge(amount, -1) for amount in [100, *MANY_AMOUNTS])

    assert find_fit(price + others) == FeeFormulaFit(frozenset(price), None)


@pytest.mark.parametrize("frequent", [3_000, 9_000])
def test_rows_decide_between_a_frequent_price_and_many_different_sales(frequent: int) -> None:
    # A price of 90.00 with a fee of 10.00. No formula explains both it and one of the 6,000 others,
    # as their fees are lower although their amounts are higher.
    price = Counter({FeeCharge(9_000, 1_000): frequent})
    others = charges(NEW, MANY_AMOUNTS[:6_000])

    fit = find_fit(price + others)

    assert fit == (
        FeeFormulaFit(frozenset(price), None)
        if frequent > 6_000
        else FeeFormulaFit(frozenset(others), NEW)
    )


def test_formulas_that_are_hard_to_tell_apart_in_the_part_are_compared_on_all_rows() -> None:
    # Every third row is taken. Only 667 of those can be explained: 666 at a price of 1.00, which
    # every percentage explains, and one that fits it by chance, with a fixed fee of 0.33.
    rows = charges(NEW, [100] * 2_000)
    for number, amount in enumerate(MANY_AMOUNTS, start=2_001):
        unexplained = 33 if number == 2_001 else -1
        rows[FeeCharge(amount, NEW.calculate_fee(amount) if number % 3 else unexplained)] += 1

    assert find_fit(rows) == FeeFormulaFit(explained(NEW, rows), NEW)


def test_formulas_that_are_equal_on_all_rows_name_none() -> None:
    prices = charges(NEW, [100, 200] * MAX_SEARCHED)
    rows = prices + Counter(FeeCharge(amount, -1) for amount in MANY_AMOUNTS)

    assert find_fit(rows) == FeeFormulaFit(frozenset(prices), None)


def test_formulas_that_win_only_in_the_part_do_not_hide_one_with_a_fifth_of_all_rows() -> None:
    # 12,500 rows, of which every third is taken. Four formulas have 2,499 rows, one less than a
    # fifth, and come first in the part. The last one has 2,504, and the fewest in the part.
    *four, last = (FeeFormula(100 * n, 10 * n) for n in range(1, 6))
    taken = [formula for formula in four for _ in range(900)] + [last] * 566
    others = [formula for formula in four for _ in range(1_599)] + [last] * 1_938
    random.Random(5).shuffle(taken)
    random.Random(6).shuffle(others)
    rows = Counter(
        FeeCharge(amount, (others if number % 3 else taken).pop().calculate_fee(amount))
        for number, amount in enumerate(range(10_000, 22_500), start=1)
    )

    assert find_fit(rows) == FeeFormulaFit(explained(last, rows), last)


def test_one_price_with_less_than_a_fifth_does_not_use_up_all_tries() -> None:
    # 12,401 rows, of which every third is taken. In the part, each percentage explains the 800
    # rows of the price, and NEW only 556. But of all rows NEW has 2,502, and the price 2,400.
    rows = Counter({FeeCharge(9_000, 1_000): 2_400})
    for number, amount in enumerate(MANY_AMOUNTS, start=2_401):
        is_new = number % 36 in {1, 2, 3, 4, 5, 6, 7, 8, 10}
        rows[FeeCharge(amount, NEW.calculate_fee(amount) if is_new else -1)] += 1

    assert find_fit(rows) == FeeFormulaFit(explained(NEW, rows), NEW)


def test_no_more_charges_are_searched_than_the_limit() -> None:
    # Of 9,999 rows every second is taken, and the formula explains only the others. So to find it
    # would mean that all of them were searched.
    rows = Counter(
        FeeCharge(amount, NEW.calculate_fee(amount) if number % 2 else -1)
        for number, amount in enumerate(range(10_000, 19_999), start=1)
    )

    assert find_fit(rows) is None


def test_other_prices_name_the_fee_of_a_frequent_one_in_a_large_group_too() -> None:
    # More than nine tenths of the sales have one price, so hundreds of formulas are close.
    price = charges(NEW, [10_000] * 10 * MAX_SEARCHED)
    others = charges(NEW, range(20_000, 20_000 + MAX_SEARCHED))
    unexplained = Counter(FeeCharge(amount, -1) for amount in MANY_AMOUNTS[:MAX_SEARCHED])

    assert find_fit(price + others + unexplained) == FeeFormulaFit(frozenset(price + others), NEW)
    assert find_fit(price + unexplained) == FeeFormulaFit(frozenset(price), None)


def test_few_charges_are_judged_exactly_however_many_rows_they_have() -> None:
    # The formulas that explain only the price of 100.00 miss 2,001 of 20,006 rows, one more than a
    # tenth. Of every fifth row they would miss 400 of 4,001, which is not too many.
    rows = charges(NEW, [10_000] * 18_005 + [20_000] * 2_001)

    assert find_fit(rows) == FeeFormulaFit(frozenset(rows), NEW)


def test_a_formula_that_explains_only_the_part_is_not_enough() -> None:
    # Every sixth row is taken, and the formula explains exactly those.
    rows = Counter(
        FeeCharge(amount, -1 if number % 6 else NEW.calculate_fee(amount))
        for number, amount in enumerate(range(10_000, 10_000 + 5 * MAX_SEARCHED + 1), start=1)
    )

    assert find_fit(rows) is None  # a sixth of all rows, and a fifth is needed
