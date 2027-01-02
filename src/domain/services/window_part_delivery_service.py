"""Decides what becomes of a message of the parts queue: it is done, or it is set aside.

The message holds a part of a window, or a section of the waiting list.
"""

from domain.models.message import build_dead_letter
from domain.models.message_codec import work_from_json
from domain.models.window_part import WindowPart
from domain.ports.message_sender_port import MessageSenderPort
from domain.services.overdue_section_service import OverdueSectionService
from domain.services.shared.deliveries import (
    PERMANENT_ERRORS,
    DeliveryOutcome,
    describe_dead_letter,
    read_body,
)
from domain.services.window_part_posting_service import WindowPartPostingService


class WindowPartDeliveryService:
    def __init__(
        self,
        window_part_posting_service: WindowPartPostingService,
        overdue_section_service: OverdueSectionService,
        dead_letter_sender_port: MessageSenderPort,
    ) -> None:
        self._window_part_posting_service = window_part_posting_service
        self._overdue_section_service = overdue_section_service
        self._dead_letter_sender_port = dead_letter_sender_port

    def deliver_part(self, body: str) -> DeliveryOutcome:
        """Act on a message that holds a part of a window or a section of the waiting list.

        Whatever has to be sent is sent before this returns, because the caller then acknowledges
        the message.
        """
        try:
            work = read_body(body, work_from_json)
            if isinstance(work, WindowPart):
                self._window_part_posting_service.post_part(work)
            else:
                self._overdue_section_service.flag_section(work)
        except PERMANENT_ERRORS as error:
            self._dead_letter_sender_port.send_messages(
                [build_dead_letter(body, describe_dead_letter(error))]
            )
            return DeliveryOutcome.DEAD_LETTERED
        return DeliveryOutcome.DONE
