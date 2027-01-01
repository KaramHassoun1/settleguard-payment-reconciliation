"""Finds the sale that a row with a garbled payment reference stands for."""

from collections import Counter
from collections.abc import Iterable, Mapping

from domain.events import Evidence, SettlementRow
from domain.matching import mismatch
from domain.payments import Card
from domain.refs import similar_refs


def sales_of(rows: Iterable[SettlementRow], cards: Mapping[str, Card]) -> dict[Evidence, str]:
    """Find the sale of each row. The result is sorted, and a row without a sale is not in it.

    The sale of a row is the only one that fits it, still waits for its row, and fits no other of
    the rows.

    `cards` must hold every card that was found for the similar references of all rows, by
    reference, those of settled sales too. If one is left out, a second sale that fits goes unseen.
    Most similar references have no card.
    """
    # A set, so that a row that is given twice counts once.
    fitting = sorted(
        {
            (row.evidence, ref)
            for row in rows
            for ref in similar_refs(row.payment_ref)
            if ref in cards and _fits(cards[ref], row)
        }
    )
    sales_per_row = Counter(evidence for evidence, _ in fitting)
    rows_per_sale = Counter(ref for _, ref in fitting)
    return {
        evidence: ref
        for evidence, ref in fitting
        if sales_per_row[evidence] == 1
        and rows_per_sale[ref] == 1
        and cards[ref].awaiting is not None
    }


def _fits(card: Card, row: SettlementRow) -> bool:
    """Whether the sale is captured with the amount, currency and fee of the row.

    Also if it has had its row. The provider can send that row twice, the second time garbled, and
    then no other sale may be settled in its place.
    """
    return card.capture is not None and mismatch(card.capture, row) is None
