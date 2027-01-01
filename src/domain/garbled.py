"""Finds the sale that a row with a garbled payment reference stands for."""

from collections import Counter
from collections.abc import Iterable, Mapping

from domain.events import Evidence, SettlementRow
from domain.matching import mismatch
from domain.payments import Card
from domain.refs import similar_refs


def fits(card: Card, row: SettlementRow) -> bool:
    """Whether the sale is captured, has had no row yet and could be settled with this one.

    Ignores the references, which differ if that of the row is garbled.
    """
    return (
        card.capture is not None
        and card.awaiting is not None
        and mismatch(card.capture, row) is None
    )


def sales_of(rows: Iterable[SettlementRow], cards: Mapping[str, Card]) -> dict[Evidence, str]:
    """Find the sale of each row that fits exactly one, if no other of the rows fits that sale.

    `cards` holds the cards that were found for the similar references of all rows, by reference.
    Most similar references have none. A row without a sale is not in the result.
    """
    # A set, so that a row that is given twice counts once.
    fitting = {
        (row.evidence, ref)
        for row in rows
        for ref in similar_refs(row.payment_ref)
        if ref in cards and fits(cards[ref], row)
    }
    sales_per_row = Counter(evidence for evidence, _ in fitting)
    rows_per_sale = Counter(ref for _, ref in fitting)
    return {
        evidence: ref
        for evidence, ref in fitting
        if sales_per_row[evidence] == 1 and rows_per_sale[ref] == 1
    }
