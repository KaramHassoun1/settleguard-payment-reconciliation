"""Starts a day in one go, for a worker without a time limit."""

from domain.models.events import DayStartedEvent
from domain.models.waiting_section import SECTIONS, WaitingSection
from domain.ports.calendar_port import CalendarPort
from domain.services.overdue_section_service import OverdueSectionService


class DayStartService:
    def __init__(
        self, calendar_port: CalendarPort, overdue_section_service: OverdueSectionService
    ) -> None:
        self._calendar_port = calendar_port
        self._overdue_section_service = overdue_section_service

    def start_day(self, event: DayStartedEvent) -> None:
        """Flag every payment that is overdue on that day. Again, or for an older day, changes
        nothing.
        """
        # The day first, then the list. A window that is posted meanwhile writes the list first and
        # then reads the day. So at least one of the two sees the other, and no payment is missed.
        self._calendar_port.advance_to_day(event.day)
        for index in range(SECTIONS):
            self._overdue_section_service.flag_section(WaitingSection(event.day, index))
