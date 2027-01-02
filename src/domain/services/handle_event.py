"""Acts on one message that holds an event, whichever queue it came from."""

from collections.abc import Callable

from domain.models.codec import from_json
from domain.models.events import DayStarted, Notice, WindowClosed
from domain.services.record_fact import RecordFact
from domain.services.record_notice import RecordNotice
from domain.services.shared.deliveries import read_body


class HandleEvent:
    """`close` acts on a close event, as CloseWindow and CloseInParts do. It returns False if the
    event has to wait for more facts.

    `start_day` acts on a day message, as StartDay and StartDayInSections do.
    """

    def __init__(
        self,
        record_fact: RecordFact,
        record_notice: RecordNotice,
        close: Callable[[WindowClosed], bool],
        start_day: Callable[[DayStarted], None],
    ) -> None:
        self._record_fact = record_fact
        self._record_notice = record_notice
        self._close = close
        self._start_day = start_day

    def __call__(self, body: str) -> bool:
        """Act on one event. True when it is done, so the message can be acknowledged.

        False for a close event that has to wait for more facts, to be delivered again later.
        Raises one of PERMANENT_ERRORS if the message can never succeed. After any other error it
        must stay unacknowledged; handling it again is safe.
        """
        event = read_body(body, from_json)
        if isinstance(event, WindowClosed):
            return self._close(event)
        if isinstance(event, DayStarted):
            self._start_day(event)
        elif isinstance(event, Notice):
            self._record_notice(event)
        else:
            self._record_fact(event)
        return True
