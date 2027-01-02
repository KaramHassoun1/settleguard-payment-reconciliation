"""Keeping the rows that came before their capture."""

from collections.abc import Sequence
from typing import Protocol

from domain.models.events import SettlementRow


class EarlyRowPort(Protocol):
    """Holds the rows that came before their capture, which may come in another window."""

    def add_early_rows(self, rows: Sequence[SettlementRow]) -> None:
        """Store rows whose capture is unknown. Again changes nothing."""
        ...

    def list_early_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        """The rows stored for the payment from that window, in no particular order."""
        ...
