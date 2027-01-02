"""Starts a day in one go, for a worker without a time limit."""

from domain.models.events import DayStarted
from domain.models.waiting import SECTIONS, Section
from domain.ports.calendar import Calendar
from domain.services.flag_section import FlagSection


class StartDay:
    def __init__(self, calendar: Calendar, flag_section: FlagSection) -> None:
        self._calendar = calendar
        self._flag_section = flag_section

    def __call__(self, event: DayStarted) -> None:
        """Flag every payment that is overdue on that day. Again, or for an older day, changes
        nothing.
        """
        # The day first, then the list. A window that is posted meanwhile writes the list first and
        # then reads the day. So at least one of the two sees the other, and no payment is missed.
        self._calendar.advance(event.day)
        for index in range(SECTIONS):
            self._flag_section(Section(event.day, index))
