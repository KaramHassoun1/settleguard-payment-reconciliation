"""Reading the facts of a window or of a part of it."""

from typing import Protocol

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.window_part import WindowPart


class FactReaderPort(Protocol):
    def list_facts_for_window(
        self, window_id: str
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        """Every capture and every row of the window, in no particular order."""
        ...

    def list_facts_for_part(
        self, part: WindowPart
    ) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
        """The captures and rows whose payment reference the part holds, in no particular order."""
        ...
