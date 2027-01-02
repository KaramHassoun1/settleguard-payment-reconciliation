"""Records the facts of a window until the window is closed."""

from domain.models.errors import FactTooLateError
from domain.models.fact import Fact, FactAddResult
from domain.ports.fact_recorder_port import FactRecorderPort


class FactRecordingService:
    def __init__(self, fact_recorder_port: FactRecorderPort) -> None:
        self._fact_recorder_port = fact_recorder_port

    def record_fact(self, fact: Fact) -> bool:
        """Store a fact. True if it is new, False if it is a redelivery.

        Raises FactTooLateError, leaving nothing stored, for a new fact whose window has closed.
        """
        match self._fact_recorder_port.add_fact(fact):
            case FactAddResult.ADDED:
                return True
            case FactAddResult.EXISTS:
                return False
            case FactAddResult.WINDOW_CLOSED:
                raise FactTooLateError(
                    f"{fact.event_id} arrived after window {fact.window_id} closed"
                )
