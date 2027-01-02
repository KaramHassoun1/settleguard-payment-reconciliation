"""The model says what the design says, and a comparison ignores nothing but what the design allows.

Both judge the ledger in other tests, so a mistake in them would hide one in the code.
"""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from itertools import chain, permutations

import pytest

from domain.models.events import (
    DayStartedEvent,
    Event,
    Evidence,
    PaymentCapturedEvent,
    SettlementRow,
)
from domain.models.fact import Fact
from domain.models.journal_entry import JournalEntry, JournalLine
from domain.models.payment_card import ExceptionClosing, PaymentChange, WaitingStatus
from domain.models.payment_match import ExceptionReason, ReconciliationException
from domain.models.payment_ref import make_ref
from tests.assembly import build_fact_posting_service
from tests.comparing import check_accounts, result_of
from tests.fakes import LedgerInMemoryAdapter, window_of
from tests.model import SWAPPED, Reported, expected_result

REF = make_ref(1)
C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")
R2 = replace(R1, window_id="w2")
R3 = replace(R1, window_id="w3")
DATES = {"w1": date(2027, 1, 1), "w2": date(2027, 1, 3), "w3": date(2027, 1, 5)}


def events_of(*facts: Fact, day: int | None = None) -> list[Event]:
    """All three windows with those facts, and the message for that day of January."""
    windows = [
        window_of(window_id, window_date, [fact for fact in facts if fact.window_id == window_id])
        for window_id, window_date in DATES.items()
    ]
    return [*chain(*windows), *([] if day is None else [DayStartedEvent(date(2027, 1, day))])]


def reported(window_id: str, reason: ExceptionReason, *events: Fact) -> Reported:
    return window_id, reason, tuple(event.evidence for event in events)


# The model, against the table under "Rules" in the design


def wrong(row: SettlementRow, by: int = 100) -> SettlementRow:
    return replace(row, gross_minor=row.gross_minor + by, net_minor=row.net_minor + by)


UNKNOWN = ExceptionReason.MISSING_IN_LEDGER
REPEATED = ExceptionReason.DUPLICATE_ROW
AMOUNT = ExceptionReason.AMOUNT_MISMATCH
R2_AGAIN = replace(R2, event_id="r2")
C1_AGAIN = replace(C1, event_id="c2")
GARBLED = replace(R2, payment_ref="PAY-1")


@pytest.mark.parametrize(
    ("facts", "status", "exceptions"),
    [
        pytest.param([C1, R1], "SETTLED", [], id="paid in its own window"),
        pytest.param([C1, R2], "SETTLED", [], id="paid in a later window"),
        pytest.param([R2], None, [reported("w2", UNKNOWN, R2)], id="no capture"),
        pytest.param(
            [C1, wrong(R2)], "CAPTURED", [reported("w2", AMOUNT, C1, R2)], id="wrong amount"
        ),
        pytest.param(
            [C1, replace(R2, net_minor=960)],
            "CAPTURED",
            [reported("w2", AMOUNT, C1, R2)],
            id="wrong net amount",
        ),
        pytest.param(
            [C1, replace(R2, fee_minor=40, net_minor=960)],
            "CAPTURED",
            [reported("w2", ExceptionReason.FEE_MISMATCH, C1, R2)],
            id="wrong fee",
        ),
        pytest.param(
            [C1, replace(wrong(R2), currency="EUR")],
            "CAPTURED",
            [reported("w2", ExceptionReason.CURRENCY_MISMATCH, C1, R2)],
            id="wrong currency comes before a wrong amount",
        ),
        pytest.param(
            [C1, wrong(R2), R3], "SETTLED", [reported("w2", AMOUNT, C1, R2)], id="wrong, then right"
        ),
        pytest.param([C1, R1, R2, R3], "SETTLED", [SWAPPED, SWAPPED], id="right in three windows"),
        pytest.param(
            [C1, R2, R2_AGAIN],
            "SETTLED",
            [reported("w2", REPEATED, R2, R2_AGAIN)],
            id="repeated within a window",
        ),
        pytest.param(
            [C1, wrong(R2), R2_AGAIN],
            "CAPTURED",
            [reported("w2", REPEATED, C1, R2, R2_AGAIN)],
            id="rows of a window that differ",
        ),
        pytest.param(
            [C1, wrong(R2), wrong(R2_AGAIN)],
            "CAPTURED",
            [reported("w2", REPEATED, R2, R2_AGAIN), reported("w2", AMOUNT, C1, R2)],
            id="a wrong row that is repeated",
        ),
        pytest.param(
            [C1, C1_AGAIN, R1, R2],
            None,
            [
                reported("w1", ExceptionReason.DUPLICATE_CAPTURE, C1, C1_AGAIN, R1),
                reported("w2", UNKNOWN, R2),
            ],
            id="two captures in one window",
        ),
    ],
)
def test_the_model_follows_the_rules(
    facts: Sequence[Fact], status: str | None, exceptions: Sequence[Reported]
) -> None:
    # Long after, so that nothing but a row can keep a payment from being overdue.
    result = expected_result(events_of(*facts, day=31))

    assert result.statuses == ({} if status is None else {REF: status})
    assert result.waiting == frozenset()
    assert result.exceptions == Counter(exceptions)
    entry_ids = [] if status is None else [f"capture:{REF}"]
    assert set(result.entries) == {*entry_ids, *([f"settle:{REF}"] * (status == "SETTLED"))}


@pytest.mark.parametrize(("day", "overdue"), [(None, False), (7, False), (8, True), (31, True)])
@pytest.mark.parametrize("garbled", [[], [GARBLED]], ids=["no row", "a garbled row"])
def test_the_model_flags_an_unpaid_payment_from_the_seventh_day_on(
    day: int | None, overdue: bool, garbled: list[Fact]
) -> None:
    result = expected_result(events_of(C1, *garbled, day=day))

    assert result.statuses == {REF: "CAPTURED"}
    assert result.waiting == (frozenset() if overdue else {REF})
    flagged = [reported("w1", ExceptionReason.MISSING_IN_SETTLEMENT, C1)] * overdue
    set_aside = [reported("w2", ExceptionReason.GARBLED_REFERENCE, row) for row in garbled]
    assert result.exceptions == Counter([*flagged, *set_aside])


def test_the_model_counts_the_waiting_days_it_is_given() -> None:
    events = events_of(C1, day=4)
    assert expected_result(events, waiting_days=4).waiting == {REF}
    assert expected_result(events, waiting_days=3).waiting == frozenset()


def test_the_model_knows_the_lines_of_each_entry() -> None:
    entries = expected_result(events_of(C1, R2)).entries

    assert entries[f"capture:{REF}"].lines == (
        JournalLine("provider_receivable", "D", 1000, "USD"),
        JournalLine("merchant_payable", "C", 1000, "USD"),
    )
    assert entries[f"settle:{REF}"].lines == (
        JournalLine("cash_in_transit", "D", 970, "USD"),
        JournalLine("provider_fees", "D", 30, "USD"),
        JournalLine("provider_receivable", "C", 1000, "USD"),
    )
    assert entries[f"settle:{REF}"].evidence == (C1.evidence, R2.evidence)


def test_the_model_takes_the_events_as_a_set() -> None:
    events = events_of(C1, wrong(R2), R3, day=31)
    assert expected_result([*events, *reversed(events)]) == expected_result(events)


def test_the_model_refuses_what_depends_on_the_order() -> None:
    with pytest.raises(ValueError, match="more than one window"):
        expected_result(events_of(C1, replace(C1, window_id="w2")))


# The comparison


def posted(*facts: Fact, order: Sequence[str] = ("w1", "w2", "w3")) -> LedgerInMemoryAdapter:
    ledger = LedgerInMemoryAdapter()
    post_windows(ledger, facts, order)
    return ledger


def post_windows(
    ledger: LedgerInMemoryAdapter, facts: Sequence[Fact], order: Sequence[str]
) -> None:
    for window_id in order:
        of_window = [fact for fact in facts if fact.window_id == window_id]
        captures = [fact for fact in of_window if isinstance(fact, PaymentCapturedEvent)]
        rows = [fact for fact in of_window if isinstance(fact, SettlementRow)]
        build_fact_posting_service(ledger, workers=1).post_facts(captures, rows, DATES[window_id])


@pytest.mark.parametrize("order", list(permutations(DATES)))
def test_which_of_the_correct_rows_settled_makes_no_difference(order: Sequence[str]) -> None:
    facts: list[Fact] = [C1, R1, R2, R2_AGAIN, R3]
    result = result_of(posted(*facts, order=order), events_of(*facts))

    assert result == result_of(posted(*facts), events_of(*facts))
    assert result == expected_result(events_of(*facts))
    # The repeat within the window is there under its own names, whatever settled the payment.
    assert result.exceptions == Counter([SWAPPED, SWAPPED, reported("w2", REPEATED, R2, R2_AGAIN)])


def test_another_amount_makes_a_difference() -> None:
    events = events_of(C1, R1, R2)
    other = posted(
        replace(C1, amount_minor=1100, expected_fee_minor=130),
        *(replace(row, gross_minor=1100, fee_minor=130) for row in (R1, R2)),
    )
    assert result_of(other, events) != result_of(posted(C1, R1, R2), events)
    # Only the amounts differ.
    assert result_of(other, events)[:3] == result_of(posted(C1, R1, R2), events)[:3]


def test_one_exception_less_makes_a_difference() -> None:
    events = events_of(C1, R1, R2, R3)
    assert result_of(posted(C1, R1, R2), events) != result_of(posted(C1, R1, R2, R3), events)


def test_another_wrong_row_makes_a_difference() -> None:
    first, second = wrong(R1), wrong(R3)
    events = events_of(C1, first, R2, second)
    assert result_of(posted(C1, first, R2), events) != result_of(posted(C1, R2, second), events)


@pytest.mark.parametrize(
    ("window_id", "rows"),
    [
        pytest.param("w3", (R2, R3), id="names a row that did not settle"),
        pytest.param("w1", (R1, R3), id="in the window of the row that settled"),
    ],
)
def test_a_duplicate_that_names_the_wrong_rows_makes_a_difference(
    window_id: str, rows: tuple[SettlementRow, SettlementRow]
) -> None:
    """The row of `w1` settles the payment, and that of `w2` is a duplicate, reported as it should.
    The exception for the row of `w3` is wrong.
    """
    ledger = posted(C1, R1, R2)
    ledger.open_exception(
        ReconciliationException(window_id, REPEATED, tuple(row.evidence for row in rows))
    )

    events = events_of(C1, R1, R2, R3)
    assert result_of(ledger, events) != result_of(posted(C1, R1, R2, R3), events)


# The check of the accounts


def change_card(
    ledger: LedgerInMemoryAdapter, entry: JournalEntry | None = None, **fields: object
) -> None:
    """Write what no step of the domain would."""
    card = ledger.get_payment_card(REF)
    after = replace(card, revision=card.revision + 1, **fields)  # type: ignore[arg-type]
    assert ledger.apply_payment_change(PaymentChange(card, after, entry))


def flag_without_the_card(ledger: LedgerInMemoryAdapter) -> None:
    change_card(ledger, awaiting=None)
    ledger.open_exception(FLAGGED)


def payout(
    entry_id: str, amount: int, ref: str = REF, account: str = "provider_receivable"
) -> JournalEntry:
    lines = (
        JournalLine("cash_in_transit", "D", amount, "USD"),
        JournalLine(account, "C", amount, "USD"),
    )
    return JournalEntry(entry_id, ref, "settlement", (C1.evidence, R2.evidence), lines)


FLAGGED = ReconciliationException("w1", ExceptionReason.MISSING_IN_SETTLEMENT, (C1.evidence,))
CLOSED = ExceptionClosing(FLAGGED, closed_by=Evidence("w2", "r1"))


@pytest.mark.parametrize(
    ("facts", "damage"),
    [
        pytest.param([C1], lambda ledger: change_card(ledger, awaiting=None), id="unexplained"),
        pytest.param(
            [C1],
            lambda ledger: change_card(ledger, awaiting=WaitingStatus.OVERDUE),
            id="overdue without an exception",
        ),
        pytest.param([C1], lambda ledger: ledger.open_exception(FLAGGED), id="flagged, but waits"),
        pytest.param(
            [C1], lambda ledger: ledger.close_exception(CLOSED), id="not flagged any more, waits"
        ),
        pytest.param(
            [C1, R1], lambda ledger: ledger.open_exception(FLAGGED), id="settled, but flagged"
        ),
        pytest.param(
            [C1, R1],
            lambda ledger: change_card(ledger, awaiting=WaitingStatus.WAITING),
            id="settled, but waits",
        ),
        pytest.param(
            [C1],
            lambda ledger: change_card(ledger, status="SETTLED", awaiting=None),
            id="settled without an entry",
        ),
        pytest.param(
            [C1],
            lambda ledger: change_card(
                ledger, payout(f"settle:{REF}", 900), status="SETTLED", awaiting=None
            ),
            id="settled with another amount",
        ),
        pytest.param(
            [C1, wrong(R2)],
            lambda ledger: change_card(ledger, awaiting=WaitingStatus.WAITING),
            id="paid wrongly, but waits",
        ),
        pytest.param([C1], flag_without_the_card, id="flagged, but its card is not"),
        pytest.param(
            [C1, R1],
            lambda ledger: change_card(
                ledger, payout("settle:again", 1000, account="provider_fees")
            ),
            id="settled twice",
        ),
        pytest.param(
            [C1, R1],
            lambda ledger: change_card(ledger, payout("settle:other", 1000, make_ref(2))),
            id="an entry of a payment without a card",
        ),
        pytest.param(
            [C1, R1],
            lambda ledger: change_card(ledger, status="CAPTURED"),
            id="an entry, but not settled",
        ),
        pytest.param(
            [C1, R1],
            lambda ledger: change_card(ledger, settled_by=R3.evidence),
            id="settled by another row than the entry names",
        ),
    ],
)
def test_the_accounts_are_refused(
    facts: Sequence[Fact], damage: Callable[[LedgerInMemoryAdapter], None]
) -> None:
    ledger = posted(*facts)
    check_accounts(ledger)

    damage(ledger)

    with pytest.raises(AssertionError):
        check_accounts(ledger)


class AltersTheList(LedgerInMemoryAdapter):
    def __init__(self, lines: set[tuple[date, str]]) -> None:
        super().__init__()
        self._lines = lines

    def list_waiting_payments(self) -> set[tuple[date, str]]:
        return self._lines


@pytest.mark.parametrize(
    "lines",
    [set(), {(DATES["w2"], REF)}, {(DATES["w1"], REF), (DATES["w1"], make_ref(2))}],
    ids=["no line", "another date", "a line without a card"],
)
def test_a_list_that_does_not_fit_the_cards_is_refused(lines: set[tuple[date, str]]) -> None:
    ledger = AltersTheList(lines)
    post_windows(ledger, [C1], ["w1"])
    with pytest.raises(AssertionError):
        check_accounts(ledger)
