"""What the format of the items promises by itself, without a table."""

from adapters.dynamodb.items import from_exception
from domain.events import Evidence
from domain.matching import ReasonCode, ReconException


def test_the_exceptions_of_one_window_are_spread_over_all_sections() -> None:
    row = Evidence("w1", "r")
    exceptions = (
        ReconException("w1", ReasonCode.MISSING_IN_LEDGER, (row, Evidence("w1", str(n))))
        for n in range(1000)
    )
    sections = {from_exception(e)[-1]["open_section"]["S"] for e in exceptions}
    assert sections == {f"OPEN#{n:02}" for n in range(16)}
