"""Finds the fee formula, one percentage plus one fixed part, behind a group of charges.

Integer arithmetic only, rounding down.
"""

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate
from typing import NamedTuple

# A formula that explains less than this could be there by chance.
MIN_ROWS = 10
MIN_SHARE = 5  # a fifth of all rows

# A formula that misses at most this share of the rows of the best one is close to it. That leaves
# out the few rows which make one of many equal formulas the best by chance.
MAX_MISSED = 10  # a tenth

# At least this share of the close formulas explain a charge of a group without a name. If one were
# enough, charges of other formulas would come along. If all had to, low prices would lose some of
# their own.
MIN_AGREED = 4  # a quarter

# The charges on which the close formulas differ tell which of them is the real one, if it explains
# so many. Up to three of ten random errors fitted one formula by chance, and where the fees of two
# formulas are mixed, a wrong one between them explains some of both.
MIN_DECIDING = 4
MIN_DECIDING_SHARE = 2  # a half

# Each percentage is tried on each charge that is searched, so this limits the time of a search.
MAX_SEARCHED = 5_000

# The formula with the most rows in the part that is searched can have too few of all rows, and the
# next one enough. Of formulas for different sales, no more than five can have a fifth each. One
# that does has more than a tenth of the part too, whatever chance does.
MAX_TRIES = 5
MIN_LIKELY = 10  # a tenth of the rows in the part

_MAX_BASIS_POINTS = 1_000
_WHOLE = 10_000  # 100% in basis points


@dataclass(frozen=True, slots=True, order=True)
class FeeFormula:
    basis_points: int  # hundredths of a percent, 0 to 1,000
    fixed_minor: int  # 0 or more

    def calculate_fee(self, amount_minor: int) -> int:
        return amount_minor * self.basis_points // _WHOLE + self.fixed_minor


class FeeCharge(NamedTuple):
    """The amount of a sale, which is above 0, and a fee for it."""

    amount_minor: int
    fee_minor: int


@dataclass(frozen=True, slots=True)
class FeeFormulaFit:
    charges: frozenset[FeeCharge]
    formula: FeeFormula | None  # None if other formulas explain nearly as much


def find_fit(rows: Mapping[FeeCharge, int]) -> FeeFormulaFit | None:
    """Find the formula that explains the most rows. `rows` holds how many rows each charge has.

    With equal counts the lowest percentage is the best, then the lowest fixed part. None if the
    best formula explains fewer than 10 rows or less than a fifth of them.

    Another formula is close to the best one if it explains at least nine tenths of the same rows.
    If none is close, the best one has a name, and the charges are those it explains.

    Otherwise the charges decide on which the close formulas differ, which are those that not all of
    them explain. If one formula explains at least 4 of them and half, only the formulas that
    explain nine tenths as many stay close. Different charges count here, not rows, as many sales at
    one other price say no more than one. If a single formula stays, it has a name, and the charges
    are those it explains. If several do, there is no name, and the charges are those that at least
    a quarter of them explain.

    All of this is exact for up to 5,000 different charges. Of a larger group, only a part is
    searched, and then two things can differ. Another formula than the best one can be chosen, one
    that explains more rows in the part, or none at all if the fees follow a pattern that the part
    happens to miss. And if the chosen one explains more than 5,000 charges, a part of them decides
    which formulas are close. The 10 rows, the fifth and the charges in the result are always judged
    on all rows, and the order of `rows` never matters.
    """
    best = _find_best(rows)
    if best is None:
        return None
    own = {charge: rows[charge] for charge in _explained(best, rows)}
    near, close = _find_close(best, own if len(own) <= MAX_SEARCHED else _take_part(own))
    if len(close) == 1:
        return FeeFormulaFit(frozenset(own), best)
    agreeing = _count_agreeing(close, near, rows)
    differing = [charge for charge in rows if agreeing[charge] < len(close)]
    left = _told_apart(close, near, differing)
    if len(left) < len(close):
        agreeing = _count_agreeing(left, near, rows)
    charges = (charge for charge, count in agreeing.items() if count * MIN_AGREED >= len(left))
    return FeeFormulaFit(frozenset(charges), left[0] if len(left) == 1 else None)


def _find_best(rows: Mapping[FeeCharge, int]) -> FeeFormula | None:
    """None if it explains too few rows."""
    total = sum(rows.values())
    searched = rows if len(rows) <= MAX_SEARCHED else _take_part(rows)
    tried: list[FeeCharge] = []
    for likely in _ranked(_search(searched, -(-sum(searched.values()) // MIN_LIKELY))):
        if any(_explains(likely, charge) for charge in tried):
            continue  # it was counted with that charge
        if len(tried) == MAX_TRIES:
            break
        # The most frequent one, as a rare one could fit by chance.
        shared = max(_explained(likely, searched), key=lambda charge: (rows[charge], charge))
        tried.append(shared)
        counts: Counter[FeeFormula] = Counter()
        for charge, formula in _explanations(_formulas_for(shared), shared.amount_minor, rows):
            counts[formula] += rows[charge]
        best = _ranked(counts)[0]
        if counts[best] >= MIN_ROWS and counts[best] * MIN_SHARE >= total:
            return best
    return None


def _find_close(best: FeeFormula, own: Mapping[FeeCharge, int]) -> tuple[int, list[FeeFormula]]:
    """Find the formulas that are close to the best one, itself included, and where they agree.

    `own` holds charges that the best one explains. All close ones give about the same fee for the
    amount in the result.
    """
    total = sum(own.values())
    may_miss = total // MAX_MISSED
    near, far = _amounts_without_ends(own, may_miss)
    # So a close formula gives the same fee as the best one for an amount up to `near`, and for one
    # from `far` on. Rounding changes each of these four fees by less than 1, so over that distance
    # the two percentages differ by less than 2 minor units. That leaves few percentages to try.
    reach = 2 * _WHOLE // (far - near) if far > near else _MAX_BASIS_POINTS
    percentages = range(
        max(best.basis_points - reach, 0), min(best.basis_points + reach, _MAX_BASIS_POINTS) + 1
    )
    return near, list(_search(own, total - may_miss, percentages))


def _count_agreeing(
    close: Collection[FeeFormula], near: int, charges: Iterable[FeeCharge]
) -> Counter[FeeCharge]:
    """Count how many of the formulas explain each charge."""
    return Counter(charge for charge, _ in _explanations(close, near, charges))


def _told_apart(
    close: list[FeeFormula], near: int, differing: Collection[FeeCharge]
) -> list[FeeFormula]:
    """Keep the formulas that explain the most of the charges, or all if even these are too few."""
    counts = Counter(formula for _, formula in _explanations(close, near, differing))
    most = max(counts.values(), default=0)
    if most < MIN_DECIDING or most * MIN_DECIDING_SHARE < len(differing):
        return close
    return [formula for formula in close if (most - counts[formula]) * MAX_MISSED <= most]


def _take_part(rows: Mapping[FeeCharge, int]) -> dict[FeeCharge, int]:
    """Take every n-th row, sorted by charge, and count how often each charge was taken.

    Every n-th charge would be wrong: it could leave out a price that most of the rows have.
    """
    step = -(-sum(rows.values()) // MAX_SEARCHED)  # rounded up
    part = {}
    passed = 0  # rows since the last one that was taken
    for charge in sorted(rows):
        taken, passed = divmod(passed + rows[charge], step)
        if taken:
            part[charge] = taken
    return part


def _search(
    rows: Mapping[FeeCharge, int],
    enough: int,
    percentages: Iterable[int] = range(_MAX_BASIS_POINTS + 1),
) -> dict[FeeFormula, int]:
    """Find the formulas that explain at least `enough` rows, and how many each explains."""
    # The charges that allow the highest percentages come first, so the others can be dropped from
    # the end. Real fees are far below 10%, and this saves most of the work.
    left = sorted(
        ((_highest_percentage(charge), *charge, count) for charge, count in rows.items()),
        reverse=True,
    )
    rows_left = sum(rows.values())
    found: dict[FeeFormula, int] = {}
    for basis_points in percentages:
        while left and left[-1][0] < basis_points:
            rows_left -= left.pop()[-1]
        if not left or rows_left < enough:
            break  # a higher percentage leaves even fewer
        counts: defaultdict[int, int] = defaultdict(int)  # by fixed part
        for _, amount, fee, count in left:
            counts[fee - amount * basis_points // _WHOLE] += count
        if max(counts.values()) >= enough:  # much faster than looking at each
            for fixed, count in counts.items():
                if count >= enough:
                    found[FeeFormula(basis_points, fixed)] = count
    return found


def _ranked(counts: Mapping[FeeFormula, int]) -> list[FeeFormula]:
    """Most rows first, then the lowest percentage, then the lowest fixed part."""
    return sorted(counts, key=lambda formula: (-counts[formula], formula))


def _formulas_for(charge: FeeCharge) -> list[FeeFormula]:
    """All formulas that explain the charge, which is one for each percentage."""
    amount, fee = charge
    return [
        FeeFormula(basis_points, fee - amount * basis_points // _WHOLE)
        for basis_points in range(_highest_percentage(charge) + 1)
    ]


def _explanations(
    formulas: Collection[FeeFormula], near: int, charges: Iterable[FeeCharge]
) -> Iterator[tuple[FeeCharge, FeeFormula]]:
    """Give each charge with each of the formulas that explains it.

    No two formulas may have the same percentage. They should give about the same fee for the
    amount `near`. Then only a few of them can give the fee of another amount, and the charge is
    compared with those alone.
    """
    by_percentage = {formula.basis_points: formula for formula in formulas}
    lowest, highest = min(by_percentage), max(by_percentage)
    fees_near = [formula.calculate_fee(near) for formula in formulas]
    least, most = min(fees_near), max(fees_near)
    for charge in charges:
        amount, fee = charge
        first, last = lowest, highest
        if gap := amount - near:
            # Rounding moves the difference between two fees by less than 1, up or down.
            ends = ((fee - most - 1) * _WHOLE // gap, (fee - least + 1) * _WHOLE // gap)
            first, last = max(min(ends), lowest), min(max(ends), highest)
        elif not least <= fee <= most:
            continue
        for basis_points in range(first, last + 1):
            formula = by_percentage.get(basis_points)
            if formula and amount * basis_points // _WHOLE + formula.fixed_minor == fee:
                yield charge, formula


def _highest_percentage(charge: FeeCharge) -> int:
    """The highest one that leaves a fixed part of 0 or more. Negative if the fee is."""
    return min(((charge.fee_minor + 1) * _WHOLE - 1) // charge.amount_minor, _MAX_BASIS_POINTS)


def _amounts_without_ends(rows: Mapping[FeeCharge, int], left_out: int) -> tuple[int, int]:
    """The lowest and the highest amount, once that many rows are left out at each end."""

    def first(charges: Sequence[FeeCharge]) -> int:
        passed = accumulate(rows[charge] for charge in charges)
        return next(
            charge.amount_minor
            for charge, count in zip(charges, passed, strict=True)
            if count > left_out
        )

    in_order = sorted(rows)
    return first(in_order), first(in_order[::-1])


def _explained(formula: FeeFormula, charges: Iterable[FeeCharge]) -> list[FeeCharge]:
    return [charge for charge in charges if _explains(formula, charge)]


def _explains(formula: FeeFormula, charge: FeeCharge) -> bool:
    return formula.calculate_fee(charge.amount_minor) == charge.fee_minor
