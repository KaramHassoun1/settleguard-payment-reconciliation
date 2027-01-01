import random
import time
from collections import Counter
from collections.abc import Iterable

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.fees import MAX_SEARCHED, MIN_ROWS, MIN_SHARE, Charge, FeeFormula, Fit, find_fit

NEW = FeeFormula(310, 30)
OTHER = FeeFormula(250, 10)
AMOUNTS = random.Random(1).sample(range(10_000, 300_000), 20_000)


def charges(formula: FeeFormula, amounts: Iterable[int]) -> Counter[Charge]:
    return Counter(Charge(amount, formula.fee_of(amount)) for amount in amounts)


def random_errors(count: int) -> Counter[Charge]:
    """Fees that follow no formula, for amounts from the end of the list."""
    rng = random.Random(2)
    amounts = AMOUNTS[len(AMOUNTS) - count :]
    return Counter(Charge(amount, rng.randint(0, amount // 10)) for amount in amounts)


def explained(formula: FeeFormula, rows: Iterable[Charge]) -> frozenset[Charge]:
    return frozenset(c for c in rows if formula.fee_of(c.amount_minor) == c.fee_minor)


@pytest.mark.parametrize(
    ("amount", "fee"), [(10_000, 340), (9_999, 339), (99, 33), (10**15 + 99, 31 * 10**12 + 33)]
)
def test_a_fee_is_exact_and_rounded_down(amount: int, fee: int) -> None:
    assert NEW.fee_of(amount) == fee


def test_a_formula_is_found_among_random_errors() -> None:
    rows = charges(NEW, AMOUNTS[:20])

    assert find_fit(rows + random_errors(80)) == Fit(frozenset(rows), NEW)  # exactly a fifth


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

    assert find_fit(rows) == Fit(frozenset(rows), None)


@pytest.mark.parametrize("first", [OTHER, FeeFormula(310, 10)], ids=["percentage", "fixed-part"])
def test_two_formulas_for_different_sales_are_told_apart(first: FeeFormula) -> None:
    # Both explain 50 sales, so the lower percentage comes first, or the lower fixed part.
    lower = charges(first, AMOUNTS[30:80])
    higher = charges(NEW, AMOUNTS[:30] + AMOUNTS[80:100])

    assert find_fit(higher + lower) == Fit(frozenset(lower), first)
    assert find_fit(higher) == Fit(frozenset(higher), NEW)


def test_equal_counts_leave_a_name_if_the_sales_differ() -> None:
    # Both formulas give 3.40 for a sale of 100.00, and each explains 20 sales of its own.
    lower = charges(FeeFormula(250, 90), [10_000, *AMOUNTS[:20]])
    higher = charges(NEW, [10_000, *AMOUNTS[20:40]])

    assert find_fit(lower | higher) == Fit(frozenset(lower), FeeFormula(250, 90))


def test_a_high_percentage_is_found_although_few_fees_reach_it() -> None:
    high = charges(FeeFormula(900, 0), AMOUNTS[:30])

    assert find_fit(high + charges(OTHER, AMOUNTS[30:55])) == Fit(
        frozenset(high), FeeFormula(900, 0)
    )


def test_a_free_sale_has_a_formula_too() -> None:
    rows = Counter({Charge(amount, 0): 1 for amount in AMOUNTS[:20]})

    assert find_fit(rows) == Fit(frozenset(rows), FeeFormula(0, 0))


def test_a_negative_fee_is_never_explained() -> None:
    refunded = Counter({Charge(amount, -5): 1 for amount in AMOUNTS[:20]})
    charged = charges(NEW, AMOUNTS[:20])

    assert find_fit(refunded) is None
    assert find_fit(refunded + charged) == Fit(frozenset(charged), NEW)


def test_percentages_end_at_ten() -> None:
    highest = FeeFormula(1_000, 0)

    fit = find_fit(charges(highest, AMOUNTS[:20]))

    assert fit is not None
    assert fit.formula == highest
    assert find_fit(charges(FeeFormula(1_100, 0), AMOUNTS[:20])) is None


# Few prices and low fees, so that many formulas share some of the sales, and many counts are equal.
_amounts = st.sampled_from([100, 200, 300, 5_000, 10_000, 20_000]) | st.integers(1, 400)
_charges = st.builds(
    lambda amount, formula: Charge(amount, formula.fee_of(amount)),
    _amounts,
    st.sampled_from([NEW, OTHER]),
) | st.builds(Charge, _amounts, st.integers(-2, 40))


@given(st.dictionaries(_charges, st.integers(1, 12), max_size=8).map(Counter))
def test_the_search_finds_what_trying_every_formula_finds(rows: Counter[Charge]) -> None:
    assert find_fit(rows) == by_definition(rows)


def by_definition(rows: Counter[Charge]) -> Fit | None:
    formulas = {
        FeeFormula(basis_points, fixed)
        for basis_points in range(1_001)
        for amount, fee in rows
        if (fixed := fee - amount * basis_points // 10_000) >= 0
    }
    fits = {formula: explained(formula, rows) for formula in formulas}
    counts = {formula: sum(rows[charge] for charge in fit) for formula, fit in fits.items()}
    best = min(formulas, key=lambda formula: (-counts[formula], formula), default=None)
    if best is None or counts[best] < MIN_ROWS or counts[best] * MIN_SHARE < rows.total():
        return None
    same = [formula for formula, fit in fits.items() if fit == fits[best]]
    return Fit(fits[best], best if same == [best] else None)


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
    # At 10%, every percentage is tried on every charge that is searched. On all of them that would
    # take several times as long as the limit below.
    highest = FeeFormula(1_000, 30)
    rows = charges(highest, range(10_000, 210_000))

    started = time.process_time()  # of this process alone, as other tests run at the same time
    fit = find_fit(rows)
    seconds = time.process_time() - started

    assert fit == Fit(frozenset(rows), highest)
    assert len(fit.charges) == 200_000
    assert seconds < 4


# More different charges than are searched, so every n-th row is taken, sorted by amount.
MANY_AMOUNTS = range(10_000, 10_000 + 2 * MAX_SEARCHED + 1)


def test_a_frequent_price_is_found_among_many_different_charges() -> None:
    # It is one charge of 10,003, but a third of the rows. Every third charge would leave it out.
    price = charges(NEW, [200] * MAX_SEARCHED)
    others = Counter(Charge(amount, -1) for amount in [100, *MANY_AMOUNTS])

    assert find_fit(price + others) == Fit(frozenset(price), None)


@pytest.mark.parametrize("frequent", [3_000, 9_000])
def test_rows_decide_between_a_frequent_price_and_many_different_sales(frequent: int) -> None:
    # A price of 90.00 with a fee of 10.00. No formula explains both it and one of the 6,000 others,
    # as their fees are lower although their amounts are higher.
    price = Counter({Charge(9_000, 1_000): frequent})
    others = charges(NEW, MANY_AMOUNTS[:6_000])

    fit = find_fit(price + others)

    assert fit == (Fit(frozenset(price), None) if frequent > 6_000 else Fit(frozenset(others), NEW))


def test_formulas_that_are_hard_to_tell_apart_in_the_part_are_compared_on_all_rows() -> None:
    # Every third row is taken. Only two of those can be explained: one at a price of 1.00, which
    # every percentage explains, and one that fits it by chance, with a fixed fee of 0.33.
    rows = charges(NEW, [100] * 5)
    for number, amount in enumerate(MANY_AMOUNTS, start=6):
        unexplained = 33 if number == 6 else -1
        rows[Charge(amount, NEW.fee_of(amount) if number % 3 else unexplained)] += 1

    assert find_fit(rows) == Fit(explained(NEW, rows), NEW)


def test_formulas_that_are_equal_on_all_rows_name_none() -> None:
    # Every fourth row is taken. That leaves out the one of 2.00, without which more are equal.
    prices = charges(NEW, [100] * MAX_SEARCHED + [200])
    rows = prices + Counter(Charge(amount, -1) for amount in MANY_AMOUNTS)

    assert find_fit(rows) == Fit(frozenset(prices), None)


def test_a_formula_that_explains_only_the_part_is_not_enough() -> None:
    # Every sixth row is taken, and the formula explains exactly those.
    rows = Counter(
        Charge(amount, -1 if number % 6 else NEW.fee_of(amount))
        for number, amount in enumerate(range(10_000, 10_000 + 5 * MAX_SEARCHED + 1), start=1)
    )

    assert find_fit(rows) is None  # a sixth of all rows, and a fifth is needed
