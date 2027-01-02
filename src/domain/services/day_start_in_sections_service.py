"""Starts a day and hands on the waiting list in sections, for a worker with a time limit."""

from domain.models.events import DayStartedEvent
from domain.models.message import OutgoingMessage
from domain.models.message_codec import section_to_json
from domain.models.waiting_section import SECTIONS, WaitingSection
from domain.ports.calendar_port import CalendarPort
from domain.ports.message_sender_port import MessageSenderPort


class DayStartInSectionsService:
    def __init__(self, calendar_port: CalendarPort, section_sender_port: MessageSenderPort) -> None:
        self._calendar_port = calendar_port
        self._section_sender_port = section_sender_port

    def start_day(self, event: DayStartedEvent) -> None:
        """Send a message for every section. After a stop at any point it can be run again."""
        # The day first, as in `DayStartService`, and for the same reason: a section is read only
        # after its message is sent.
        self._calendar_port.advance_to_day(event.day)
        self._section_sender_port.send_messages(
            [
                OutgoingMessage(section_to_json(WaitingSection(event.day, index)))
                for index in range(SECTIONS)
            ]
        )
