"""What every store of payment cards must do, with its waiting list and the rows it keeps."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from itertools import count, islice

import pytest

from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.journal import capture_entry, settlement_entry
from domain.models.matching import (
    Match,
    ReasonCode,
    ReconException,
    garbled_reference,
    missing_in_settlement,
)
from domain.models.payments import (
    Card,
    CaseRef,
    Change,
    Closing,
    capture_payment,
    find_wrong_row,
    flag_overdue,
    note_window,
    settle,
    settle_in_case,
)
from domain.models.refs import make_ref
from domain.models.waiting import SECTIONS, section_of
from tests.assembly import AnyLedger
from tests.fakes import contents

REF = make_ref(1)
DEC_31, JAN_1, JAN_2 = date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)

C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
LATE = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")
WRONG = replace(LATE, gross_minor=1100, net_minor=1070)
FLAGGED = missing_in_settlement(C1)
WRONG_FEE = replace(LATE, fee_minor=40, net_minor=960)
FEE_MISMATCH = ReconException("w9", ReasonCode.FEE_MISMATCH, (C1.evidence, WRONG_FEE.evidence))
GARBLED_ROW = replace(LATE, payment_ref="PAY-0000000001-96")
GARBLED = garbled_reference(GARBLED_ROW)

type Step = Callable[[Card], Change]


def capture(card: Card) -> Change:
    return capture_payment(card, C1, JAN_1, has_rows=False)


def capture_with_rows(card: Card) -> Change:
    return capture_payment(card, C1, JAN_1, has_rows=True)


def note(card: Card) -> Change:
    return note_window(card, "w9")


def pay(card: Card) -> Change:
    return settle(card, Match(C1, LATE))


def pay_wrongly(card: Card) -> Change:
    return find_wrong_row(card, WRONG)


def approve_fee(card: Card) -> Change:
    return settle_in_case(card, C1, WRONG_FEE, FEE_MISMATCH, CaseRef(7))


def approve_garbled(card: Card) -> Change:
    return settle_in_case(card, C1, GARBLED_ROW, GARBLED, CaseRef(7))


def apply(ledger: AnyLedger, *steps: Step) -> Card:
    """Take the steps one after the other, and return the card they lead to."""
    card = Card(REF)
    for step in steps:
        change = step(card)
        assert ledger.apply(change) is True
        card = change.after
    return card


def test_a_change_is_applied_once(ledger: AnyLedger) -> None:
    change = capture(Card(REF))
    assert ledger.apply(change) is True
    assert ledger.apply(change) is False
    assert ledger.card(REF) == change.after
    assert ledger.entries() == [change.entry]
    assert ledger.waiting() == {(JAN_1, REF)}


def test_a_payment_that_nothing_is_known_of_has_an_empty_card(ledger: AnyLedger) -> None:
    assert ledger.card(REF) == Card(REF)
    assert ledger.cards() == []


def test_hundreds_of_cards_are_read_by_their_references(ledger: AnyLedger) -> None:
    refs = [make_ref(number) for number in range(250)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda ref: wait_since(ledger, ref, JAN_1), refs))
    unasked, *asked = refs
    unknown = make_ref(250)

    cards = ledger.cards_of([*asked, unknown])

    stored = {card.payment_ref: card for card in ledger.cards()}
    assert stored.pop(unasked).revision == 1
    assert cards == {**stored, unknown: Card(unknown)}


def test_references_can_be_repeated_unknown_or_empty(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    assert ledger.cards_of([REF] * 3) == {REF: card}
    assert ledger.cards_of({make_ref(2)}) == {make_ref(2): Card(make_ref(2))}
    assert ledger.cards_of([]) == {}


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([capture, flag_overdue, pay], id="paid-after-the-flag"),
        pytest.param([capture, flag_overdue, pay_wrongly, pay], id="paid-wrongly-first"),
        pytest.param(
            [note, lambda card: note_window(card, "w9#x"), capture, pay], id="paid-before-the-sale"
        ),
        pytest.param([note, capture, approve_fee], id="settled-by-a-case"),
    ],
)
def test_a_card_is_read_back_as_written_after_every_step(
    ledger: AnyLedger, steps: Sequence[Step]
) -> None:
    card = Card(REF)
    for step in steps:
        change = step(card)
        assert ledger.apply(change) is True
        card = change.after
        assert ledger.card(REF) == card
        assert ledger.cards() == [card]


def test_only_a_captured_payment_has_a_status(ledger: AnyLedger) -> None:
    card = apply(ledger, note)
    assert ledger.payment_statuses() == {}
    assert ledger.cards() == [card]
    captured = capture(card)
    ledger.apply(captured)
    assert ledger.payment_statuses() == {REF: "CAPTURED"}
    ledger.apply(pay(captured.after))
    assert ledger.payment_statuses() == {REF: "SETTLED"}


@pytest.mark.parametrize(
    ("steps", "waiting"),
    [
        pytest.param([note], set(), id="no-capture-yet"),
        pytest.param([capture], {(JAN_1, REF)}, id="without-a-row"),
        pytest.param([capture_with_rows], set(), id="with-a-row"),
        pytest.param([note, capture], set(), id="rows-came-first"),
        pytest.param([capture, pay], set(), id="settled"),
        pytest.param([capture, pay_wrongly], set(), id="wrong-row"),
        pytest.param([capture, flag_overdue], set(), id="flagged"),
        pytest.param([capture, flag_overdue, pay], set(), id="settled-after-the-flag"),
        pytest.param([capture, approve_garbled], set(), id="settled-by-a-case"),
    ],
)
def test_the_waiting_list_follows_the_card(
    ledger: AnyLedger, steps: Sequence[Step], waiting: set[tuple[date, str]]
) -> None:
    apply(ledger, *steps)
    assert ledger.waiting() == waiting


@pytest.mark.parametrize("row", [pay, pay_wrongly])
def test_flagging_opens_an_exception_and_a_row_closes_it(ledger: AnyLedger, row: Step) -> None:
    card = apply(ledger, capture, flag_overdue)
    assert ledger.exceptions() == [FLAGGED]
    assert ledger.closed_exceptions() == []

    assert ledger.apply(row(card)) is True

    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [Closing(FLAGGED, closed_by=LATE.evidence)]


def test_a_case_settles_a_payment_and_closes_the_exception_of_its_row(ledger: AnyLedger) -> None:
    card = apply(ledger, capture_with_rows)
    ledger.open(FEE_MISMATCH)

    change = approve_fee(card)
    assert ledger.apply(change) is True
    assert ledger.apply(change) is False

    assert ledger.card(REF) == change.after
    assert ledger.payment_statuses() == {REF: "SETTLED"}
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == [
        capture_entry(C1),
        settlement_entry(Match(C1, WRONG_FEE)),
    ]
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [Closing(FEE_MISMATCH, CaseRef(7))]


def by_reason(closings: Sequence[Closing]) -> list[Closing]:
    return sorted(closings, key=lambda closing: closing.exception.reason)


def test_a_case_closes_the_exception_of_an_overdue_payment_too(ledger: AnyLedger) -> None:
    card = apply(ledger, capture, flag_overdue)
    ledger.open(GARBLED)

    assert ledger.apply(approve_garbled(card)) is True

    closed = [Closing(GARBLED, CaseRef(7)), Closing(FLAGGED, CaseRef(7))]
    assert ledger.exceptions() == []
    assert by_reason(ledger.closed_exceptions()) == closed
    # As when the window of the row is posted again.
    ledger.open(GARBLED)
    assert ledger.exceptions() == []
    assert by_reason(ledger.closed_exceptions()) == closed


@pytest.mark.parametrize("closed", [GARBLED, FLAGGED], ids=["garbled", "overdue"])
@pytest.mark.parametrize("step", [1, -1], ids=["in-order", "reversed"])
def test_a_change_writes_nothing_if_one_of_its_exceptions_is_closed(
    ledger: AnyLedger, closed: ReconException, step: int
) -> None:
    card = apply(ledger, capture, flag_overdue)
    ledger.open(GARBLED)
    ledger.close(Closing(closed, closed_by=Evidence("w5", "r5")))
    before = contents(ledger)
    change = approve_garbled(card)
    assert len(change.closes) == 2
    assert ledger.apply(replace(change, closes=change.closes[::step])) is False
    assert contents(ledger) == before


@pytest.mark.parametrize(
    ("known", "late", "moved"),
    [
        # `late` is decided on the card that the steps in `known` lead to, but `moved` comes first.
        pytest.param([], capture, note, id="capture-after-a-note"),
        pytest.param([], capture, capture_with_rows, id="capture-after-a-capture"),
        pytest.param([], note, capture, id="note-after-the-capture"),
        pytest.param([capture], pay, flag_overdue, id="settlement-after-the-flag"),
        pytest.param([capture], flag_overdue, pay, id="flag-after-the-settlement"),
        pytest.param([capture], pay_wrongly, flag_overdue, id="wrong-row-after-the-flag"),
        pytest.param([capture, flag_overdue], pay, pay_wrongly, id="settlement-after-a-wrong-row"),
        pytest.param([capture, flag_overdue], pay_wrongly, pay, id="wrong-row-after-settlement"),
        pytest.param([capture_with_rows], approve_fee, pay, id="case-after-the-correct-row"),
        pytest.param([capture_with_rows], pay, approve_fee, id="correct-row-after-the-case"),
        pytest.param([capture], approve_garbled, flag_overdue, id="case-after-the-flag"),
    ],
)
def test_a_change_made_from_an_old_card_writes_nothing(
    ledger: AnyLedger, known: Sequence[Step], late: Step, moved: Step
) -> None:
    card = apply(ledger, *known)
    assert ledger.apply(moved(card)) is True
    before = contents(ledger)
    assert ledger.apply(late(card)) is False
    assert contents(ledger) == before


def test_a_change_made_from_a_card_that_is_not_stored_writes_nothing(ledger: AnyLedger) -> None:
    unknown = note(Card(REF)).after
    before = contents(ledger)
    assert ledger.apply(note_window(unknown, "w8")) is False
    assert ledger.apply(capture(unknown)) is False
    assert contents(ledger) == before


def test_an_entry_that_exists_stops_the_whole_change(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    before = contents(ledger)
    # The card is as it was read, so that only the entry can stop it.
    assert ledger.apply(replace(pay(card), entry=capture_entry(C1))) is False
    assert contents(ledger) == before


def test_a_change_never_replaces_an_exception(ledger: AnyLedger) -> None:
    waiting = apply(ledger, capture)
    ledger.open(FLAGGED)
    before = contents(ledger)
    assert ledger.apply(flag_overdue(waiting)) is False
    assert contents(ledger) == before

    ledger.close(Closing(FLAGGED, closed_by=Evidence("w5", "r5")))
    before = contents(ledger)
    assert ledger.apply(flag_overdue(waiting)) is False
    overdue = replace(flag_overdue(waiting).after, revision=waiting.revision)
    assert ledger.apply(pay(overdue)) is False
    assert contents(ledger) == before


def test_eight_racing_settlements_settle_once(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    matches = [Match(C1, replace(LATE, window_id=f"w{n}")) for n in range(2, 10)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(ledger.apply, [settle(card, match) for match in matches]))
    assert results.count(True) == 1
    assert results.count(False) == 7
    winner = matches[results.index(True)]
    assert ledger.card(REF) == settle(card, winner).after
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == [
        capture_entry(C1),
        settlement_entry(winner),
    ]
    assert ledger.waiting() == set()


def refs_of(section: int, size: int) -> list[str]:
    """The first references that belong to the section."""
    return list(islice((ref for ref in map(make_ref, count()) if section_of(ref) == section), size))


def wait_since(ledger: AnyLedger, ref: str, window_date: date) -> None:
    sale = replace(C1, payment_ref=ref, event_id=f"c-{ref}")
    assert ledger.apply(capture_payment(Card(ref), sale, window_date, has_rows=False))


def test_the_waiting_list_is_read_by_section_and_date(ledger: AnyLedger) -> None:
    first, second, third, other = *refs_of(3, 3), *refs_of(4, 1)
    # Neither in the order of the dates nor in that of the references.
    wait_since(ledger, second, JAN_2)
    wait_since(ledger, first, JAN_1)
    wait_since(ledger, third, DEC_31)
    wait_since(ledger, other, JAN_1)

    assert list(ledger.waiting_since(3, date(2026, 12, 30))) == []
    assert list(ledger.waiting_since(3, DEC_31)) == [third]
    assert list(ledger.waiting_since(3, JAN_1)) == [third, first]
    assert list(ledger.waiting_since(3, JAN_2)) == [third, first, second]
    assert list(ledger.waiting_since(4, JAN_2)) == [other]
    assert list(ledger.waiting_since(5, JAN_2)) == []
    assert ledger.waiting() == {(DEC_31, third), (JAN_1, first), (JAN_2, second), (JAN_1, other)}


def test_no_waiting_payment_is_missing_from_the_sections(ledger: AnyLedger) -> None:
    refs = [ref for section in range(SECTIONS) for ref in refs_of(section, 1)]
    for ref in refs:
        wait_since(ledger, ref, JAN_1)
    assert ledger.waiting() == {(JAN_1, ref) for ref in refs}
    assert [list(ledger.waiting_since(n, JAN_1)) for n in range(SECTIONS)] == [[r] for r in refs]


def test_payments_can_leave_the_waiting_list_while_it_is_read(ledger: AnyLedger) -> None:
    refs = refs_of(3, 5)
    for ref in refs:
        wait_since(ledger, ref, JAN_1)
    flagged = []
    for ref in ledger.waiting_since(3, JAN_1):
        assert ledger.apply(flag_overdue(ledger.card(ref)))
        flagged.append(ref)
    assert flagged == refs
    assert ledger.waiting() == set()


def by_id(rows: Sequence[SettlementRow]) -> list[SettlementRow]:
    return sorted(rows, key=lambda row: row.event_id)


def test_rows_are_kept_by_payment_and_window(ledger: AnyLedger) -> None:
    in_a = [replace(LATE, window_id="a", event_id=id) for id in ("r1", "r2", "b#r1")]
    in_a_b = [replace(LATE, window_id="a#b", event_id="r1")]
    of_another = [replace(LATE, window_id="a", event_id="r3", payment_ref=make_ref(2))]
    for rows in (in_a, in_a_b, of_another, in_a):
        ledger.keep_rows(rows)

    assert by_id(ledger.kept_rows(REF, "a")) == by_id(in_a)
    assert ledger.kept_rows(REF, "a#b") == in_a_b
    assert ledger.kept_rows(make_ref(2), "a") == of_another
    assert ledger.kept_rows(REF, "b") == []


def test_kept_rows_are_not_taken_for_anything_else(ledger: AnyLedger) -> None:
    # Whatever a provider calls its rows, also like the parts of the ledger.
    names = ["ENTRY", "PAYMENT", "EXC", "EVIDENCE#00001", f"2027-01-01#{REF}"]
    rows = [replace(LATE, event_id=name) for name in names]
    ledger.keep_rows(rows)
    assert not any(contents(ledger))
    assert by_id(ledger.kept_rows(REF, "w9")) == by_id(rows)


def test_thousands_of_rows_are_kept_for_one_payment(ledger: AnyLedger) -> None:
    # With IDs as long as an event may have them, they are more than one page of 1 MB.
    rows = [
        replace(LATE, window_id="w" * 128, event_id=f"{n:04}".ljust(128, "x")) for n in range(3000)
    ]
    ledger.keep_rows(rows)
    assert by_id(ledger.kept_rows(REF, "w" * 128)) == rows
