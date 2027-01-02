"""Records the notices of the provider."""

from domain.models.events import Notice
from domain.ports.notice_recorder_port import NoticeRecorderPort


class NoticeRecordingService:
    def __init__(self, notice_recorder_port: NoticeRecorderPort) -> None:
        self._notice_recorder_port = notice_recorder_port

    def record_notice(self, notice: Notice) -> bool:
        """Store a notice. True if it is new, False if it is a redelivery.

        Raises FactConflictError, leaving the stored one as it is, if its ID holds other content.
        """
        return self._notice_recorder_port.add_notice(notice)
