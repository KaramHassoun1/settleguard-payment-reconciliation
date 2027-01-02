"""Records the notices of the provider."""

from domain.models.events import Notice
from domain.ports.notices import NoticeRecorder


class RecordNotice:
    def __init__(self, notices: NoticeRecorder) -> None:
        self._notices = notices

    def __call__(self, notice: Notice) -> bool:
        """Store a notice. True if it is new, False if it is a redelivery.

        Raises FactConflict, leaving the stored one as it is, if its ID holds other content.
        """
        return self._notices.add(notice)
