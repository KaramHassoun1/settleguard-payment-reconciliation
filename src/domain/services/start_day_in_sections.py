"""Starts a day and hands on the waiting list in sections, for a worker with a time limit."""

from domain.models.codec import section_to_json
from domain.models.events import DayStarted
from domain.models.messages import OutgoingMessage
from domain.models.waiting import SECTIONS, Section
from domain.ports.calendar import Calendar
from domain.ports.queues import MessageSender


class StartDayInSections:
    def __init__(self, calendar: Calendar, sections: MessageSender) -> None:
        self._calendar = calendar
        self._sections = sections

    def __call__(self, event: DayStarted) -> None:
        """Send a message for every section. After a stop at any point it can be run again."""
        # The day first, as in `StartDay`, and for the same reason: a section is read only after
        # its message is sent.
        self._calendar.advance(event.day)
        self._sections.send(
            [
                OutgoingMessage(section_to_json(Section(event.day, index)))
                for index in range(SECTIONS)
            ]
        )
