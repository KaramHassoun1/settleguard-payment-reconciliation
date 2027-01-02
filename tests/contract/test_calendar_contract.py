"""What every calendar must do."""

import random
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from domain.ports.calendar import Calendar

DAY = date(2027, 1, 8)


def test_a_new_calendar_has_no_day(calendar: Calendar) -> None:
    assert calendar.latest() is None


def test_the_calendar_moves_to_a_later_day(calendar: Calendar) -> None:
    # Later in the year, in the next month and in the next year.
    for day in (DAY, date(2027, 1, 10), date(2027, 2, 1), date(2028, 1, 1)):
        calendar.advance(day)
        assert calendar.latest() == day


@pytest.mark.parametrize("day", [DAY, date(2027, 1, 7), date(2026, 12, 31), date(2000, 1, 1)])
def test_the_calendar_never_goes_back(calendar: Calendar, day: date) -> None:
    calendar.advance(DAY)
    calendar.advance(day)
    assert calendar.latest() == DAY


def test_the_latest_of_racing_days_stays(calendar: Calendar) -> None:
    days = [DAY + timedelta(days=n) for n in range(40)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(calendar.advance, random.Random(1).sample(days, len(days))))
    assert calendar.latest() == days[-1]
