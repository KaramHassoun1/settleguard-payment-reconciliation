"""What the format of the items promises by itself, without a table."""

from domain.models.events import Evidence
from domain.models.payment_match import ExceptionReason, ReconciliationException
from external.dynamodb.adapters.items import from_exception


def test_the_exceptions_of_one_window_are_spread_over_all_sections() -> None:
    row = Evidence("w1", "r")
    exceptions = (
        ReconciliationException(
            "w1", ExceptionReason.MISSING_IN_LEDGER, (row, Evidence("w1", str(n)))
        )
        for n in range(1000)
    )
    sections = {from_exception(e)[-1]["open_section"]["S"] for e in exceptions}
    assert sections == {f"OPEN#{n:02}" for n in range(16)}
