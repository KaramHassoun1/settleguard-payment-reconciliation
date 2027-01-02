"""Opening and closing an exception."""

from typing import Protocol

from domain.models.payment_card import ExceptionClosing
from domain.models.payment_match import ReconciliationException


class ExceptionWriterPort(Protocol):
    def open_exception(self, e: ReconciliationException) -> None:
        """Store the exception, unless it is already there, open or closed."""
        ...

    def close_exception(self, closing: ExceptionClosing) -> None:
        """Store the exception as closed, whether or not it is there. Final."""
        ...
