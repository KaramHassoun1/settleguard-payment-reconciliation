"""Compares what a ledger holds with what is expected of it, whatever order it came about in."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import replace

from domain.models.events import Event, Evidence
from domain.models.journal import Entry
from domain.models.matching import ReasonCode, ReconException
from domain.models.payments import Awaiting
from domain.ports.ledger import LedgerReader
from synthetic.history import History
from tests.model import EITHER, SWAPPED, Expected, Reported, interchangeable_rows

# What a wrong payout of a payment is reported as, with the capture in the evidence.
_WRONG_ROWS = {
    ReasonCode.DUPLICATE_ROW,
    ReasonCode.CURRENCY_MISMATCH,
    ReasonCode.AMOUNT_MISMATCH,
    ReasonCode.FEE_MISMATCH,
}


def result_of(ledger: LedgerReader, events: Iterable[Event]) -> Expected:
    """What the ledger holds, in the form of the model.

    If a payment has correct rows in several windows, the first one processed settles it. The entry
    then names EITHER in place of that row, and so does the exception for each of the others, as
    long as it names the row that settled the payment and the other one, in the window of the other.
    An exception that names anything else stays as it is. Nothing else is replaced.
    """
    either = interchangeable_rows(events)
    entries: dict[str, Entry] = {}
    swapped: set[Reported] = set()
    for entry in ledger.entries():
        rows = either.get(entry.payment_ref, frozenset())
        entries[entry.entry_id] = replace(
            entry, evidence=tuple(EITHER if e in rows else e for e in entry.evidence)
        )
        for settled_by in rows.intersection(entry.evidence):
            swapped |= {_duplicate(settled_by, other) for other in rows - {settled_by}}

    exceptions = Counter(
        SWAPPED if reported in swapped else reported
        for reported in map(_reported, ledger.exceptions())
    )
    waiting = frozenset(ref for _, ref in ledger.waiting())
    return Expected(ledger.payment_statuses(), waiting, exceptions, entries)


def answer_key_of(history: History) -> tuple[object, ...]:
    """Everything of an Expected that the stories tell, which is all but the entries."""
    exceptions = Counter(map(_reported, history.exceptions))
    for rows in history.paid_twice.values():
        exceptions[SWAPPED] += len(rows) - 1
    return history.statuses, history.waiting, exceptions


def check_accounts(ledger: LedgerReader) -> None:
    """Every posted payment is accounted for, whatever came and in whatever order.

    It is settled, waiting, overdue with an open exception, or has an open exception for the rows
    that came, and never two of these at once.
    """
    statuses = ledger.payment_statuses()
    cards = {card.payment_ref: card for card in ledger.cards()}
    open_by_evidence: defaultdict[Evidence, set[ReasonCode]] = defaultdict(set)
    for e in ledger.exceptions():
        for evidence in e.evidence:
            open_by_evidence[evidence].add(e.reason)

    entries: defaultdict[str, list[Entry]] = defaultdict(list)
    for entry in ledger.entries():
        entries[entry.payment_ref].append(entry)
    assert entries.keys() == statuses.keys()

    on_the_list = {ref for _, ref in ledger.waiting()}
    for ref, status in statuses.items():
        card = cards[ref]
        assert card.capture is not None
        reasons = open_by_evidence[card.capture.evidence]
        states = {
            "settled": status == "SETTLED",
            "waiting": ref in on_the_list,
            "overdue": ReasonCode.MISSING_IN_SETTLEMENT in reasons,
            "paid wrongly": status != "SETTLED" and not reasons.isdisjoint(_WRONG_ROWS),
        }
        assert sum(states.values()) == 1, f"{ref} is {status} and {states}"
        assert states["overdue"] == (card.awaiting is Awaiting.OVERDUE), ref

        kinds = sorted(entry.kind for entry in entries[ref])
        assert kinds == ["capture", *(["settlement"] if states["settled"] else [])], ref
        # The card names the row that settled the payment, and it is the one that was posted.
        posted = [entry.evidence[1] for entry in entries[ref] if entry.kind == "settlement"]
        assert posted == ([] if card.settled_by is None else [card.settled_by]), ref
        receivable = sum(
            line.signed_minor
            for entry in entries[ref]
            for line in entry.lines
            if line.account == "provider_receivable"
        )
        assert receivable == (0 if states["settled"] else card.capture.amount_minor), ref

    assert ledger.waiting() == {
        (card.window_date, card.payment_ref)
        for card in cards.values()
        if card.awaiting is Awaiting.WAITING
    }

    # No longer flagged, so a row must have come.
    captures = {card.capture.evidence: card for card in cards.values() if card.capture}
    for closing in ledger.closed_exceptions():
        if closing.exception.reason is ReasonCode.MISSING_IN_SETTLEMENT:
            [evidence] = closing.exception.evidence
            assert captures[evidence].awaiting is None, closing


def _duplicate(settled_by: Evidence, other: Evidence) -> Reported:
    return other.window_id, ReasonCode.DUPLICATE_ROW, tuple(sorted((settled_by, other)))


def _reported(e: ReconException) -> Reported:
    return e.window_id, e.reason, e.evidence
