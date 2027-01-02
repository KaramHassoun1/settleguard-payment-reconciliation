"""What every store of payment cards must do, with its waiting list and the rows it keeps."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from itertools import count, islice

import pytest

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.journal_entry import build_capture_entry, build_settlement_entry
from domain.models.payment_card import (
    CaseRef,
    ExceptionClosing,
    PaymentCard,
    PaymentChange,
    capture_payment,
    flag_payment_overdue,
    mark_row_wrong,
    note_window_on_card,
    settle_payment,
    settle_payment_by_case,
)
from domain.models.payment_match import (
    ExceptionReason,
    PaymentMatch,
    ReconciliationException,
    build_garbled_reference_exception,
    build_missing_in_settlement_exception,
)
from domain.models.payment_ref import make_ref
from domain.models.waiting_section import SECTIONS, calculate_section
from tests.assembly import AnyLedger
from tests.fakes import contents

REF = make_ref(1)
DEC_31, JAN_1, JAN_2 = date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)

C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
LATE = SettlementRow("r1", "w9", REF, 1000, 30, 970, "USD")
WRONG = replace(LATE, gross_minor=1100, net_minor=1070)
FLAGGED = build_missing_in_settlement_exception(C1)
WRONG_FEE = replace(LATE, fee_minor=40, net_minor=960)
FEE_MISMATCH = ReconciliationException(
    "w9", ExceptionReason.FEE_MISMATCH, (C1.evidence, WRONG_FEE.evidence)
)
GARBLED_ROW = replace(LATE, payment_ref="PAY-0000000001-96")
GARBLED = build_garbled_reference_exception(GARBLED_ROW)

type Step = Callable[[PaymentCard], PaymentChange]


def capture(card: PaymentCard) -> PaymentChange:
    return capture_payment(card, C1, JAN_1, has_rows=False)


def capture_with_rows(card: PaymentCard) -> PaymentChange:
    return capture_payment(card, C1, JAN_1, has_rows=True)


def note(card: PaymentCard) -> PaymentChange:
    return note_window_on_card(card, "w9")


def pay(card: PaymentCard) -> PaymentChange:
    return settle_payment(card, PaymentMatch(C1, LATE))


def pay_wrongly(card: PaymentCard) -> PaymentChange:
    return mark_row_wrong(card, WRONG)


def approve_fee(card: PaymentCard) -> PaymentChange:
    return settle_payment_by_case(card, C1, WRONG_FEE, FEE_MISMATCH, CaseRef(7))


def approve_garbled(card: PaymentCard) -> PaymentChange:
    return settle_payment_by_case(card, C1, GARBLED_ROW, GARBLED, CaseRef(7))


def apply(ledger: AnyLedger, *steps: Step) -> PaymentCard:
    """Take the steps one after the other, and return the card they lead to."""
    card = PaymentCard(REF)
    for step in steps:
        change = step(card)
        assert ledger.apply_payment_change(change) is True
        card = change.after
    return card


def test_a_change_is_applied_once(ledger: AnyLedger) -> None:
    change = capture(PaymentCard(REF))
    assert ledger.apply_payment_change(change) is True
    assert ledger.apply_payment_change(change) is False
    assert ledger.get_payment_card(REF) == change.after
    assert ledger.list_entries() == [change.entry]
    assert ledger.list_waiting_payments() == {(JAN_1, REF)}


def test_a_payment_that_nothing_is_known_of_has_an_empty_card(ledger: AnyLedger) -> None:
    assert ledger.get_payment_card(REF) == PaymentCard(REF)
    assert ledger.list_payment_cards() == []


def test_hundreds_of_cards_are_read_by_their_references(ledger: AnyLedger) -> None:
    refs = [make_ref(number) for number in range(250)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda ref: wait_since(ledger, ref, JAN_1), refs))
    unasked, *asked = refs
    unknown = make_ref(250)

    cards = ledger.list_payment_cards_by_ref([*asked, unknown])

    stored = {card.payment_ref: card for card in ledger.list_payment_cards()}
    assert stored.pop(unasked).revision == 1
    assert cards == {**stored, unknown: PaymentCard(unknown)}


def test_references_can_be_repeated_unknown_or_empty(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    assert ledger.list_payment_cards_by_ref([REF] * 3) == {REF: card}
    assert ledger.list_payment_cards_by_ref({make_ref(2)}) == {
        make_ref(2): PaymentCard(make_ref(2))
    }
    assert ledger.list_payment_cards_by_ref([]) == {}


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([capture, flag_payment_overdue, pay], id="paid-after-the-flag"),
        pytest.param([capture, flag_payment_overdue, pay_wrongly, pay], id="paid-wrongly-first"),
        pytest.param(
            [note, lambda card: note_window_on_card(card, "w9#x"), capture, pay],
            id="paid-before-the-sale",
        ),
        pytest.param([note, capture, approve_fee], id="settled-by-a-case"),
    ],
)
def test_a_card_is_read_back_as_written_after_every_step(
    ledger: AnyLedger, steps: Sequence[Step]
) -> None:
    card = PaymentCard(REF)
    for step in steps:
        change = step(card)
        assert ledger.apply_payment_change(change) is True
        card = change.after
        assert ledger.get_payment_card(REF) == card
        assert ledger.list_payment_cards() == [card]


def test_only_a_captured_payment_has_a_status(ledger: AnyLedger) -> None:
    card = apply(ledger, note)
    assert ledger.list_payment_statuses() == {}
    assert ledger.list_payment_cards() == [card]
    captured = capture(card)
    ledger.apply_payment_change(captured)
    assert ledger.list_payment_statuses() == {REF: "CAPTURED"}
    ledger.apply_payment_change(pay(captured.after))
    assert ledger.list_payment_statuses() == {REF: "SETTLED"}


@pytest.mark.parametrize(
    ("steps", "waiting"),
    [
        pytest.param([note], set(), id="no-capture-yet"),
        pytest.param([capture], {(JAN_1, REF)}, id="without-a-row"),
        pytest.param([capture_with_rows], set(), id="with-a-row"),
        pytest.param([note, capture], set(), id="rows-came-first"),
        pytest.param([capture, pay], set(), id="settled"),
        pytest.param([capture, pay_wrongly], set(), id="wrong-row"),
        pytest.param([capture, flag_payment_overdue], set(), id="flagged"),
        pytest.param([capture, flag_payment_overdue, pay], set(), id="settled-after-the-flag"),
        pytest.param([capture, approve_garbled], set(), id="settled-by-a-case"),
    ],
)
def test_the_waiting_list_follows_the_card(
    ledger: AnyLedger, steps: Sequence[Step], waiting: set[tuple[date, str]]
) -> None:
    apply(ledger, *steps)
    assert ledger.list_waiting_payments() == waiting


@pytest.mark.parametrize("row", [pay, pay_wrongly])
def test_flagging_opens_an_exception_and_a_row_closes_it(ledger: AnyLedger, row: Step) -> None:
    card = apply(ledger, capture, flag_payment_overdue)
    assert ledger.list_open_exceptions() == [FLAGGED]
    assert ledger.list_closed_exceptions() == []

    assert ledger.apply_payment_change(row(card)) is True

    assert ledger.list_open_exceptions() == []
    assert ledger.list_closed_exceptions() == [ExceptionClosing(FLAGGED, closed_by=LATE.evidence)]


def test_a_case_settles_a_payment_and_closes_the_exception_of_its_row(ledger: AnyLedger) -> None:
    card = apply(ledger, capture_with_rows)
    ledger.open_exception(FEE_MISMATCH)

    change = approve_fee(card)
    assert ledger.apply_payment_change(change) is True
    assert ledger.apply_payment_change(change) is False

    assert ledger.get_payment_card(REF) == change.after
    assert ledger.list_payment_statuses() == {REF: "SETTLED"}
    assert sorted(ledger.list_entries(), key=lambda e: e.entry_id) == [
        build_capture_entry(C1),
        build_settlement_entry(PaymentMatch(C1, WRONG_FEE)),
    ]
    assert ledger.list_open_exceptions() == []
    assert ledger.list_closed_exceptions() == [ExceptionClosing(FEE_MISMATCH, CaseRef(7))]


def by_reason(closings: Sequence[ExceptionClosing]) -> list[ExceptionClosing]:
    return sorted(closings, key=lambda closing: closing.exception.reason)


def test_a_case_closes_the_exception_of_an_overdue_payment_too(ledger: AnyLedger) -> None:
    card = apply(ledger, capture, flag_payment_overdue)
    ledger.open_exception(GARBLED)

    assert ledger.apply_payment_change(approve_garbled(card)) is True

    closed = [ExceptionClosing(GARBLED, CaseRef(7)), ExceptionClosing(FLAGGED, CaseRef(7))]
    assert ledger.list_open_exceptions() == []
    assert by_reason(ledger.list_closed_exceptions()) == closed
    # As when the window of the row is posted again.
    ledger.open_exception(GARBLED)
    assert ledger.list_open_exceptions() == []
    assert by_reason(ledger.list_closed_exceptions()) == closed


@pytest.mark.parametrize("closed", [GARBLED, FLAGGED], ids=["garbled", "overdue"])
@pytest.mark.parametrize("step", [1, -1], ids=["in-order", "reversed"])
def test_a_change_writes_nothing_if_one_of_its_exceptions_is_closed(
    ledger: AnyLedger, closed: ReconciliationException, step: int
) -> None:
    card = apply(ledger, capture, flag_payment_overdue)
    ledger.open_exception(GARBLED)
    ledger.close_exception(ExceptionClosing(closed, closed_by=Evidence("w5", "r5")))
    before = contents(ledger)
    change = approve_garbled(card)
    assert len(change.closes) == 2
    assert ledger.apply_payment_change(replace(change, closes=change.closes[::step])) is False
    assert contents(ledger) == before


@pytest.mark.parametrize(
    ("known", "late", "moved"),
    [
        # `late` is decided on the card that the steps in `known` lead to, but `moved` comes first.
        pytest.param([], capture, note, id="capture-after-a-note"),
        pytest.param([], capture, capture_with_rows, id="capture-after-a-capture"),
        pytest.param([], note, capture, id="note-after-the-capture"),
        pytest.param([capture], pay, flag_payment_overdue, id="settlement-after-the-flag"),
        pytest.param([capture], flag_payment_overdue, pay, id="flag-after-the-settlement"),
        pytest.param([capture], pay_wrongly, flag_payment_overdue, id="wrong-row-after-the-flag"),
        pytest.param(
            [capture, flag_payment_overdue], pay, pay_wrongly, id="settlement-after-a-wrong-row"
        ),
        pytest.param(
            [capture, flag_payment_overdue], pay_wrongly, pay, id="wrong-row-after-settlement"
        ),
        pytest.param([capture_with_rows], approve_fee, pay, id="case-after-the-correct-row"),
        pytest.param([capture_with_rows], pay, approve_fee, id="correct-row-after-the-case"),
        pytest.param([capture], approve_garbled, flag_payment_overdue, id="case-after-the-flag"),
    ],
)
def test_a_change_made_from_an_old_card_writes_nothing(
    ledger: AnyLedger, known: Sequence[Step], late: Step, moved: Step
) -> None:
    card = apply(ledger, *known)
    assert ledger.apply_payment_change(moved(card)) is True
    before = contents(ledger)
    assert ledger.apply_payment_change(late(card)) is False
    assert contents(ledger) == before


def test_a_change_made_from_a_card_that_is_not_stored_writes_nothing(ledger: AnyLedger) -> None:
    unknown = note(PaymentCard(REF)).after
    before = contents(ledger)
    assert ledger.apply_payment_change(note_window_on_card(unknown, "w8")) is False
    assert ledger.apply_payment_change(capture(unknown)) is False
    assert contents(ledger) == before


def test_an_entry_that_exists_stops_the_whole_change(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    before = contents(ledger)
    # The card is as it was read, so that only the entry can stop it.
    assert ledger.apply_payment_change(replace(pay(card), entry=build_capture_entry(C1))) is False
    assert contents(ledger) == before


def test_a_change_never_replaces_an_exception(ledger: AnyLedger) -> None:
    waiting = apply(ledger, capture)
    ledger.open_exception(FLAGGED)
    before = contents(ledger)
    assert ledger.apply_payment_change(flag_payment_overdue(waiting)) is False
    assert contents(ledger) == before

    ledger.close_exception(ExceptionClosing(FLAGGED, closed_by=Evidence("w5", "r5")))
    before = contents(ledger)
    assert ledger.apply_payment_change(flag_payment_overdue(waiting)) is False
    overdue = replace(flag_payment_overdue(waiting).after, revision=waiting.revision)
    assert ledger.apply_payment_change(pay(overdue)) is False
    assert contents(ledger) == before


def test_eight_racing_settlements_settle_once(ledger: AnyLedger) -> None:
    card = apply(ledger, capture)
    matches = [PaymentMatch(C1, replace(LATE, window_id=f"w{n}")) for n in range(2, 10)]
    with ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(
                ledger.apply_payment_change, [settle_payment(card, match) for match in matches]
            )
        )
    assert results.count(True) == 1
    assert results.count(False) == 7
    winner = matches[results.index(True)]
    assert ledger.get_payment_card(REF) == settle_payment(card, winner).after
    assert sorted(ledger.list_entries(), key=lambda e: e.entry_id) == [
        build_capture_entry(C1),
        build_settlement_entry(winner),
    ]
    assert ledger.list_waiting_payments() == set()


def refs_of(section: int, size: int) -> list[str]:
    """The first references that belong to the section."""
    return list(
        islice((ref for ref in map(make_ref, count()) if calculate_section(ref) == section), size)
    )


def wait_since(ledger: AnyLedger, ref: str, window_date: date) -> None:
    sale = replace(C1, payment_ref=ref, event_id=f"c-{ref}")
    assert ledger.apply_payment_change(
        capture_payment(PaymentCard(ref), sale, window_date, has_rows=False)
    )


def test_the_waiting_list_is_read_by_section_and_date(ledger: AnyLedger) -> None:
    first, second, third, other = *refs_of(3, 3), *refs_of(4, 1)
    # Neither in the order of the dates nor in that of the references.
    wait_since(ledger, second, JAN_2)
    wait_since(ledger, first, JAN_1)
    wait_since(ledger, third, DEC_31)
    wait_since(ledger, other, JAN_1)

    assert list(ledger.list_waiting_payment_refs(3, date(2026, 12, 30))) == []
    assert list(ledger.list_waiting_payment_refs(3, DEC_31)) == [third]
    assert list(ledger.list_waiting_payment_refs(3, JAN_1)) == [third, first]
    assert list(ledger.list_waiting_payment_refs(3, JAN_2)) == [third, first, second]
    assert list(ledger.list_waiting_payment_refs(4, JAN_2)) == [other]
    assert list(ledger.list_waiting_payment_refs(5, JAN_2)) == []
    assert ledger.list_waiting_payments() == {
        (DEC_31, third),
        (JAN_1, first),
        (JAN_2, second),
        (JAN_1, other),
    }


def test_no_waiting_payment_is_missing_from_the_sections(ledger: AnyLedger) -> None:
    refs = [ref for section in range(SECTIONS) for ref in refs_of(section, 1)]
    for ref in refs:
        wait_since(ledger, ref, JAN_1)
    assert ledger.list_waiting_payments() == {(JAN_1, ref) for ref in refs}
    assert [list(ledger.list_waiting_payment_refs(n, JAN_1)) for n in range(SECTIONS)] == [
        [r] for r in refs
    ]


def test_payments_can_leave_the_waiting_list_while_it_is_read(ledger: AnyLedger) -> None:
    refs = refs_of(3, 5)
    for ref in refs:
        wait_since(ledger, ref, JAN_1)
    flagged = []
    for ref in ledger.list_waiting_payment_refs(3, JAN_1):
        assert ledger.apply_payment_change(flag_payment_overdue(ledger.get_payment_card(ref)))
        flagged.append(ref)
    assert flagged == refs
    assert ledger.list_waiting_payments() == set()


def by_id(rows: Sequence[SettlementRow]) -> list[SettlementRow]:
    return sorted(rows, key=lambda row: row.event_id)


def test_rows_are_kept_by_payment_and_window(ledger: AnyLedger) -> None:
    in_a = [replace(LATE, window_id="a", event_id=id) for id in ("r1", "r2", "b#r1")]
    in_a_b = [replace(LATE, window_id="a#b", event_id="r1")]
    of_another = [replace(LATE, window_id="a", event_id="r3", payment_ref=make_ref(2))]
    for rows in (in_a, in_a_b, of_another, in_a):
        ledger.add_early_rows(rows)

    assert by_id(ledger.list_early_rows(REF, "a")) == by_id(in_a)
    assert ledger.list_early_rows(REF, "a#b") == in_a_b
    assert ledger.list_early_rows(make_ref(2), "a") == of_another
    assert ledger.list_early_rows(REF, "b") == []


def test_kept_rows_are_not_taken_for_anything_else(ledger: AnyLedger) -> None:
    # Whatever a provider calls its rows, also like the parts of the ledger.
    names = ["ENTRY", "PAYMENT", "EXC", "EVIDENCE#00001", f"2027-01-01#{REF}"]
    rows = [replace(LATE, event_id=name) for name in names]
    ledger.add_early_rows(rows)
    assert not any(contents(ledger))
    assert by_id(ledger.list_early_rows(REF, "w9")) == by_id(rows)


def test_thousands_of_rows_are_kept_for_one_payment(ledger: AnyLedger) -> None:
    # With IDs as long as an event may have them, they are more than one page of 1 MB.
    rows = [
        replace(LATE, window_id="w" * 128, event_id=f"{n:04}".ljust(128, "x")) for n in range(3000)
    ]
    ledger.add_early_rows(rows)
    assert by_id(ledger.list_early_rows(REF, "w" * 128)) == rows
