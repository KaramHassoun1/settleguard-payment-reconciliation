"""Looking up facts of any window by their evidence."""

from collections.abc import Collection
from typing import Protocol

from domain.models.events import Evidence
from domain.models.fact import Fact


class FactFinderPort(Protocol):
    def list_facts_by_evidence(self, evidence: Collection[Evidence]) -> dict[Evidence, Fact]:
        """The facts that the evidence names, from any window. What is not stored is left out."""
        ...
