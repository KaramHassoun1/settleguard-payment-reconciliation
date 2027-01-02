import pytest

from domain.models.amount_text import format_amount, format_fee_formula
from domain.models.events import CURRENCIES
from domain.models.fee_formula import FeeFormula


@pytest.mark.parametrize(
    ("minor", "currency", "text"),
    [
        (136_000, "EUR", "1,360.00"),
        (123_456_789, "USD", "1,234,567.89"),
        (5, "EUR", "0.05"),
        (0, "EUR", "0.00"),
        (-5, "EUR", "-0.05"),
        (-136_050, "EUR", "-1,360.50"),
        (10**17 + 1, "EUR", "1,000,000,000,000,000.01"),  # a float would lose the cent
        (1360, "JPY", "1,360"),
        (-1360, "JPY", "-1,360"),
        (1360, "XYZ", "1360 minor units"),
        (-1360, "XYZ", "-1360 minor units"),
    ],
)
def test_an_amount_is_written_as_its_currency_is(minor: int, currency: str, text: str) -> None:
    assert format_amount(minor, currency) == text


@pytest.mark.parametrize("currency", sorted(CURRENCIES))
def test_the_decimals_of_every_currency_of_our_books_are_known(currency: str) -> None:
    assert "minor units" not in format_amount(1, currency)


@pytest.mark.parametrize(
    ("formula", "currency", "text"),
    [
        (FeeFormula(310, 30), "EUR", "3.1% + 0.30"),
        (FeeFormula(315, 30), "EUR", "3.15% + 0.30"),
        (FeeFormula(300, 5), "USD", "3% + 0.05"),
        (FeeFormula(5, 0), "EUR", "0.05% + 0.00"),
        (FeeFormula(0, 30), "EUR", "0% + 0.30"),
        (FeeFormula(1_000, 1_000), "EUR", "10% + 10.00"),
        (FeeFormula(310, 30), "JPY", "3.1% + 30"),
        (FeeFormula(310, 30), "XYZ", "3.1% + 30 minor units"),
    ],
)
def test_a_formula_is_written_as_percentage_and_fixed_part(
    formula: FeeFormula, currency: str, text: str
) -> None:
    assert format_fee_formula(formula, currency) == text
