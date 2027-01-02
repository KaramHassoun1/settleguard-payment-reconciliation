"""Writes amounts and fee formulas as a person reads them."""

from domain.models.fee_formula import FeeFormula

# For each currency of our books.
_DECIMALS = {"USD": 2, "EUR": 2, "JPY": 0}


def format_amount(minor: int, currency: str) -> str:
    """Without the currency. A row may name one whose decimals are not known: "1360 minor units"."""
    decimals = _DECIMALS.get(currency)
    if decimals is None:
        return f"{minor} minor units"
    whole, rest = divmod(abs(minor), 10**decimals)
    sign = "-" if minor < 0 else ""
    return f"{sign}{whole:,}" + (f".{rest:0{decimals}d}" if decimals else "")


def format_fee_formula(formula: FeeFormula, currency: str) -> str:
    """Such as "3.1% + 0.30"."""
    whole, hundredths = divmod(formula.basis_points, 100)
    percentage = f"{whole}.{hundredths:02d}".rstrip("0").rstrip(".")
    return f"{percentage}% + {format_amount(formula.fixed_minor, currency)}"
