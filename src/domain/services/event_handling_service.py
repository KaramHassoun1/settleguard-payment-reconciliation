"""Acts on one message that holds an event, whichever queue it came from."""

from collections.abc import Callable

from domain.models.events import DayStartedEvent, Notice, WindowClosedEvent
from domain.models.message_codec import event_from_json
from domain.services.fact_recording_service import FactRecordingService
from domain.services.notice_recording_service import NoticeRecordingService
from domain.services.shared.deliveries import read_body


class EventHandlingService:
    """`close_window` acts on a close event, as WindowClosingService and WindowClosingInPartsService
    do. It returns False if the event has to wait for more facts.

    `start_day` acts on a day message, as DayStartService and DayStartInSectionsService do.
    """

    def __init__(
        self,
        fact_recording_service: FactRecordingService,
        notice_recording_service: NoticeRecordingService,
        close_window: Callable[[WindowClosedEvent], bool],
        start_day: Callable[[DayStartedEvent], None],
    ) -> None:
        self._fact_recording_service = fact_recording_service
        self._notice_recording_service = notice_recording_service
        self._close_window = close_window
        self._start_day = start_day

    def handle_event(self, body: str) -> bool:
        """Act on one event. True when it is done, so the message can be acknowledged.

        False for a close event that has to wait for more facts, to be delivered again later.
        Raises one of PERMANENT_ERRORS if the message can never succeed. After any other error it
        must stay unacknowledged; handling it again is safe.
        """
        event = read_body(body, event_from_json)
        if isinstance(event, WindowClosedEvent):
            return self._close_window(event)
        if isinstance(event, DayStartedEvent):
            self._start_day(event)
        elif isinstance(event, Notice):
            self._notice_recording_service.record_notice(event)
        else:
            self._fact_recording_service.record_fact(event)
        return True
