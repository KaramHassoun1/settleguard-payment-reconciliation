"""Decides what becomes of a delivered part of a window: it is done, or it is set aside."""

from application.codec import part_from_json
from application.deliveries import PERMANENT_ERRORS, Outcome, dead_letter_reason, read_body
from application.messages import dead_letter
from application.ports import MessageSender
from application.use_cases.post_part import PostPart


class DeliverPart:
    def __init__(self, post_part: PostPart, dead_letters: MessageSender) -> None:
        self._post_part = post_part
        self._dead_letters = dead_letters

    def __call__(self, body: str) -> Outcome:
        """Act on a message that holds a part of a window.

        Whatever has to be sent is sent before this returns, because the caller then acknowledges
        the message.
        """
        try:
            self._post_part(read_body(body, part_from_json))
        except PERMANENT_ERRORS as error:
            self._dead_letters.send([dead_letter(body, dead_letter_reason(error))])
            return Outcome.DEAD_LETTERED
        return Outcome.DONE
