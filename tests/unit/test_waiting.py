from collections import Counter
from datetime import date

import pytest

from domain.models.payment_ref import make_ref
from domain.models.waiting_section import (
    SECTIONS,
    WAITING_DAYS,
    calculate_last_overdue_date,
    calculate_section,
    require_waiting_days,
)
from domain.models.window_part import BUCKETS, calculate_bucket


def test_sections_are_equal_ranges_of_the_buckets() -> None:
    refs = [make_ref(n) for n in range(16_000)]
    sections = Counter(map(calculate_section, refs))
    assert SECTIONS == 16
    assert set(sections) == set(range(16))
    assert all(800 < size < 1200 for size in sections.values())
    # Written out, because the stored lines are found by it: 65,536 buckets are 4,096 for each.
    assert BUCKETS == 65_536
    assert all(calculate_section(ref) == calculate_bucket(ref) // 4096 for ref in refs)


def test_a_payment_of_1_january_is_overdue_on_the_8th() -> None:
    assert WAITING_DAYS == 7
    assert calculate_last_overdue_date(date(2027, 1, 8), WAITING_DAYS) == date(2027, 1, 1)
    assert calculate_last_overdue_date(date(2027, 1, 7), WAITING_DAYS) == date(2026, 12, 31)


@pytest.mark.parametrize("days", [1, 7, 365])
def test_a_payment_may_wait_for_up_to_a_year(days: int) -> None:
    require_waiting_days(days)


@pytest.mark.parametrize("days", [-1, 0, 366])
def test_other_waiting_times_are_refused(days: int) -> None:
    with pytest.raises(ValueError, match=f"between 1 and 365: {days}"):
        require_waiting_days(days)
