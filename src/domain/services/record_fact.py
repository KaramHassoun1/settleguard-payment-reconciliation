"""Records the facts of a window until the window is closed."""

from domain.models.errors import LateFact
from domain.models.facts import AddResult, Fact
from domain.ports.facts import FactRecorder


class RecordFact:
    def __init__(self, facts: FactRecorder) -> None:
        self._facts = facts

    def __call__(self, fact: Fact) -> bool:
        """Store a fact. True if it is new, False if it is a redelivery.

        Raises LateFact, leaving nothing stored, for a new fact whose window has closed.
        """
        match self._facts.add(fact):
            case AddResult.ADDED:
                return True
            case AddResult.EXISTS:
                return False
            case AddResult.WINDOW_CLOSED:
                raise LateFact(f"{fact.event_id} arrived after window {fact.window_id} closed")
