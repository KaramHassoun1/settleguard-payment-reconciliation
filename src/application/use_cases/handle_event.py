"""Acts on one message that holds an event, whichever queue it came from."""

from collections.abc import Callable

from application.codec import from_json
from application.deliveries import read_body
from application.use_cases.record_fact import RecordFact
from domain.events import WindowClosed


class HandleEvent:
    """`close` acts on a close event, as CloseWindow and CloseInParts do.

    It returns False if the event has to wait for more facts.
    """

    def __init__(self, record_fact: RecordFact, close: Callable[[WindowClosed], bool]) -> None:
        self._record_fact = record_fact
        self._close = close

    def __call__(self, body: str) -> bool:
        """Act on one event. True when it is done, so the message can be acknowledged.

        False for a close event that has to wait for more facts, to be delivered again later.
        Raises one of PERMANENT_ERRORS if the message can never succeed. After any other error it
        must stay unacknowledged; handling it again is safe.
        """
        event = read_body(body, from_json)
        if isinstance(event, WindowClosed):
            return self._close(event)
        self._record_fact(event)
        return True
