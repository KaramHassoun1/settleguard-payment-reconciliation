"""Finds the sale that a row with a garbled payment reference stands for."""

from collections import Counter
from collections.abc import Iterable, Mapping

from domain.models.events import Evidence, SettlementRow
from domain.models.payment_card import PaymentCard
from domain.models.payment_match import find_mismatch
from domain.models.payment_ref import list_similar_refs


def list_payments_for_garbled_rows(
    rows: Iterable[SettlementRow], cards: Mapping[str, PaymentCard]
) -> dict[Evidence, str]:
    """Find the sale of each row. The result is sorted, and a row without a sale is not in it.

    The sale of a row is the only one that it can stand for, and still waits for its row. No other
    of the rows can stand for it.

    `cards` must hold every card that was found for the similar references of all rows, by
    reference, those of settled sales too. If one is left out, a second possible sale goes unseen.
    Most similar references have no card.
    """
    # A set, so that a row that is given twice counts once.
    possible = sorted(
        {
            (row.evidence, ref)
            for row in rows
            for ref in list_similar_refs(row.payment_ref)
            if ref in cards and _can_stand_for(row, cards[ref])
        }
    )
    sales_per_row = Counter(evidence for evidence, _ in possible)
    rows_per_sale = Counter(ref for _, ref in possible)
    return {
        evidence: ref
        for evidence, ref in possible
        if sales_per_row[evidence] == 1
        and rows_per_sale[ref] == 1
        and cards[ref].awaiting is not None
    }


def _can_stand_for(row: SettlementRow, card: PaymentCard) -> bool:
    """Whether the row can be meant for the payment, as far as its amount, currency and fee tell.

    Also if the payment has had a row. The provider can send that row twice, the second time
    garbled, and then no other sale may be settled in its place. If that row came before the
    capture, the terms of the sale are not known yet, so any row can be meant for it.
    """
    if card.capture is None:
        return bool(card.noted_windows)
    return find_mismatch(card.capture, row) is None
