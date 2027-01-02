"""What every calendar must do."""

import random
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from domain.ports.calendar_port import CalendarPort

DAY = date(2027, 1, 8)


def test_a_new_calendar_has_no_day(calendar: CalendarPort) -> None:
    assert calendar.find_latest_day() is None


def test_the_calendar_moves_to_a_later_day(calendar: CalendarPort) -> None:
    # Later in the year, in the next month and in the next year.
    for day in (DAY, date(2027, 1, 10), date(2027, 2, 1), date(2028, 1, 1)):
        calendar.advance_to_day(day)
        assert calendar.find_latest_day() == day


@pytest.mark.parametrize("day", [DAY, date(2027, 1, 7), date(2026, 12, 31), date(2000, 1, 1)])
def test_the_calendar_never_goes_back(calendar: CalendarPort, day: date) -> None:
    calendar.advance_to_day(DAY)
    calendar.advance_to_day(day)
    assert calendar.find_latest_day() == DAY


def test_the_latest_of_racing_days_stays(calendar: CalendarPort) -> None:
    days = [DAY + timedelta(days=n) for n in range(40)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(calendar.advance_to_day, random.Random(1).sample(days, len(days))))
    assert calendar.find_latest_day() == days[-1]
