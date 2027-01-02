"""What a window holds, and what can become of a fact that is added to it."""

from enum import StrEnum, auto

from domain.models.events import PaymentCapturedEvent, SettlementRow

Fact = PaymentCapturedEvent | SettlementRow


class FactAddResult(StrEnum):
    ADDED = auto()
    EXISTS = auto()
    WINDOW_CLOSED = auto()
