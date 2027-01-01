"""Finds the fee formula, one percentage plus one fixed part, behind a group of charges.

Integer arithmetic only, rounding down.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

# A formula that explains less than this could be there by chance.
MIN_ROWS = 10
MIN_SHARE = 5  # a fifth of all rows

# Each percentage is tried on each charge that is searched, so this limits the time of a search.
MAX_SEARCHED = 5_000

_MAX_BASIS_POINTS = 1_000
_WHOLE = 10_000  # 100% in basis points


@dataclass(frozen=True, slots=True, order=True)
class FeeFormula:
    basis_points: int  # hundredths of a percent, 0 to 1,000
    fixed_minor: int  # 0 or more

    def fee_of(self, amount_minor: int) -> int:
        return amount_minor * self.basis_points // _WHOLE + self.fixed_minor


class Charge(NamedTuple):
    """The amount of a sale, which is above 0, and a fee for it."""

    amount_minor: int
    fee_minor: int


@dataclass(frozen=True, slots=True)
class Fit:
    charges: frozenset[Charge]  # those it explains
    formula: FeeFormula | None  # None if several formulas explain the same charges


def find_fit(rows: Mapping[Charge, int]) -> Fit | None:
    """Find the formula that explains the most rows. `rows` holds how many rows each charge has.

    With equal counts the lowest percentage wins, then the lowest fixed part. None if the best
    formula explains fewer than 10 rows or less than a fifth of them.

    A large group is searched in part, but that only chooses one charge. All formulas for that
    charge are then counted on all rows, so those that are equal in the part are told apart.
    """
    searched = rows if len(rows) <= MAX_SEARCHED else _take_part(rows)
    likely = _search(searched)
    if likely is None:
        return None
    # The most frequent one, as a rare one could fit by chance.
    shared = max(_explained(likely, searched), key=lambda charge: (rows[charge], charge))

    counts = _count_formulas_for(shared, rows)
    best = max(counts.values())
    if best < MIN_ROWS or best * MIN_SHARE < sum(rows.values()):
        return None
    formula, *rivals = sorted(formula for formula, count in counts.items() if count == best)
    charges = frozenset(_explained(formula, rows))
    # The counts are equal, so a rival that explains all of these charges explains no others.
    has_equal = any(all(_explains(rival, charge) for charge in charges) for rival in rivals)
    return Fit(charges, None if has_equal else formula)


def _take_part(rows: Mapping[Charge, int]) -> dict[Charge, int]:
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


def _search(rows: Mapping[Charge, int]) -> FeeFormula | None:
    """Try every percentage on every charge. None if all fees are negative."""
    # The charges that allow the highest percentages come first, so the others can be dropped from
    # the end. Real fees are far below 10%, and this saves most of the work.
    left = sorted(
        ((_highest_percentage(charge), *charge, count) for charge, count in rows.items()),
        reverse=True,
    )
    rows_left = sum(rows.values())
    best, most = None, 0
    for basis_points in range(_MAX_BASIS_POINTS + 1):
        while left and left[-1][0] < basis_points:
            rows_left -= left.pop()[-1]
        if rows_left <= most:
            break  # no higher percentage can explain more
        counts: defaultdict[int, int] = defaultdict(int)  # by fixed part
        for _, amount, fee, count in left:
            counts[fee - amount * basis_points // _WHOLE] += count
        top = max(counts.values())
        if top > most:
            most = top
            best = FeeFormula(basis_points, min(f for f, count in counts.items() if count == top))
    return best


def _count_formulas_for(shared: Charge, rows: Mapping[Charge, int]) -> dict[FeeFormula, int]:
    """Count the rows that each formula explains, for all formulas that explain `shared`.

    There is one for each percentage. For another amount, only a few percentages give the
    difference between the two fees, so a charge is compared with those alone.
    """
    fixed_parts = [
        shared.fee_minor - shared.amount_minor * basis_points // _WHOLE
        for basis_points in range(_highest_percentage(shared) + 1)
    ]
    counts = [rows[shared]] * len(fixed_parts)
    for (amount, fee), count in rows.items():
        gap = amount - shared.amount_minor
        if gap == 0:
            continue  # `shared` itself, or another fee for its amount, which none of them gives
        # Rounding moves the difference between the two fees by less than 1, up or down.
        extra = fee - shared.fee_minor
        first, last = sorted(((extra - 1) * _WHOLE // gap, (extra + 1) * _WHOLE // gap))
        for basis_points in range(max(first, 0), min(last + 1, len(fixed_parts))):
            if fee - amount * basis_points // _WHOLE == fixed_parts[basis_points]:
                counts[basis_points] += count
    return {
        FeeFormula(basis_points, fixed): count
        for basis_points, (fixed, count) in enumerate(zip(fixed_parts, counts, strict=True))
    }


def _highest_percentage(charge: Charge) -> int:
    """The highest one that leaves a fixed part of 0 or more. Negative if the fee is."""
    return min(((charge.fee_minor + 1) * _WHOLE - 1) // charge.amount_minor, _MAX_BASIS_POINTS)


def _explained(formula: FeeFormula, charges: Iterable[Charge]) -> list[Charge]:
    return [charge for charge in charges if _explains(formula, charge)]


def _explains(formula: FeeFormula, charge: Charge) -> bool:
    return formula.fee_of(charge.amount_minor) == charge.fee_minor
