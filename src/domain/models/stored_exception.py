"""An exception as the ledger holds it."""

from dataclasses import dataclass

from domain.models.events import Evidence
from domain.models.payment_card import CaseRef
from domain.models.payment_match import ReconciliationException


@dataclass(frozen=True, slots=True)
class StoredException:
    """What is stored of an exception now.

    `exception` has the first 1,000 pieces of evidence at most. An ID is made from all of them, so
    `exception.exception_id` can be another ID than the one it is stored under. Go by the ID that
    it was found by.
    """

    exception: ReconciliationException
    # None if it is in no case, and for every closed one, even if it was in a case before.
    case: int | None
    closed_by: Evidence | CaseRef | None  # None while it is open
