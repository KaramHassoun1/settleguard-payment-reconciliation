"""Decides what becomes of a message of the parts queue: it is done, or it is set aside.

The message holds a part of a window, or a section of the waiting list.
"""

from domain.models.codec import work_from_json
from domain.models.messages import dead_letter
from domain.models.parts import Part
from domain.ports.queues import MessageSender
from domain.services.flag_section import FlagSection
from domain.services.post_part import PostPart
from domain.services.shared.deliveries import (
    PERMANENT_ERRORS,
    Outcome,
    dead_letter_reason,
    read_body,
)


class DeliverPart:
    def __init__(
        self, post_part: PostPart, flag_section: FlagSection, dead_letters: MessageSender
    ) -> None:
        self._post_part = post_part
        self._flag_section = flag_section
        self._dead_letters = dead_letters

    def __call__(self, body: str) -> Outcome:
        """Act on a message that holds a part of a window or a section of the waiting list.

        Whatever has to be sent is sent before this returns, because the caller then acknowledges
        the message.
        """
        try:
            work = read_body(body, work_from_json)
            if isinstance(work, Part):
                self._post_part(work)
            else:
                self._flag_section(work)
        except PERMANENT_ERRORS as error:
            self._dead_letters.send([dead_letter(body, dead_letter_reason(error))])
            return Outcome.DEAD_LETTERED
        return Outcome.DONE
