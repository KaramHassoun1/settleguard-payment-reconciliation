from collections.abc import Callable
from dataclasses import replace
from datetime import date

import pytest

from domain.errors import PostingConflict
from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.journal import capture_entry, settlement_entry
from domain.matching import Match, missing_in_settlement
from domain.payments import (
    Awaiting,
    Card,
    Change,
    Closing,
    capture_payment,
    find_wrong_row,
    flag_overdue,
    note_window,
    settle,
)
from domain.refs import make_ref

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)

C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")
LATE = replace(R1, window_id="w9")
WRONG = replace(LATE, gross_minor=1100, net_minor=1070)

NEW = Card(REF)
NOTED = Card(REF, revision=1, noted_windows=frozenset({"w2"}))
WAITING = Card(REF, 1, C1, JAN_1, "CAPTURED", Awaiting.WAITING)
OVERDUE = replace(WAITING, revision=2, awaiting=Awaiting.OVERDUE)
# Captured, and a row was found that does not settle it.
UNSETTLED = replace(WAITING, revision=2, awaiting=None)
SETTLED = replace(WAITING, revision=2, status="SETTLED", awaiting=None, settled_by=LATE.evidence)


def test_a_capture_without_a_row_waits() -> None:
    assert capture_payment(NEW, C1, JAN_1, has_rows=False) == Change(
        before=NEW,
        after=Card(
            REF,
            revision=1,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            awaiting=Awaiting.WAITING,
        ),
        entry=capture_entry(C1),
    )


def test_a_capture_with_rows_in_its_window_does_not_wait() -> None:
    assert capture_payment(NEW, C1, JAN_1, has_rows=True) == Change(
        before=NEW,
        after=Card(REF, revision=1, capture=C1, window_date=JAN_1, status="CAPTURED"),
        entry=capture_entry(C1),
    )


def test_a_capture_whose_rows_came_first_does_not_wait_and_keeps_their_windows() -> None:
    assert capture_payment(NOTED, C1, JAN_1, has_rows=False) == Change(
        before=NOTED,
        after=Card(
            REF,
            revision=2,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            noted_windows=frozenset({"w2"}),
        ),
        entry=capture_entry(C1),
    )


def test_every_window_that_brings_rows_before_the_capture_is_noted() -> None:
    first = note_window(NEW, "w2")
    assert first == Change(before=NEW, after=NOTED)
    assert note_window(NOTED, "w3") == Change(
        before=NOTED, after=Card(REF, revision=2, noted_windows=frozenset({"w2", "w3"}))
    )


@pytest.mark.parametrize("card", [WAITING, UNSETTLED], ids=["waiting", "after a wrong row"])
def test_a_correct_row_settles_a_payment_that_is_not_overdue(card: Card) -> None:
    assert settle(card, Match(C1, LATE)) == Change(
        before=card,
        after=Card(
            REF,
            revision=card.revision + 1,
            capture=C1,
            window_date=JAN_1,
            status="SETTLED",
            settled_by=Evidence("w9", "r1"),
        ),
        entry=settlement_entry(Match(C1, LATE)),
    )


def test_a_correct_row_settles_an_overdue_payment_and_closes_its_exception() -> None:
    assert settle(OVERDUE, Match(C1, LATE)) == Change(
        before=OVERDUE,
        after=Card(
            REF,
            revision=3,
            capture=C1,
            window_date=JAN_1,
            status="SETTLED",
            settled_by=Evidence("w9", "r1"),
        ),
        entry=settlement_entry(Match(C1, LATE)),
        closes=Closing(missing_in_settlement(C1), closed_by=Evidence("w9", "r1")),
    )


def test_a_wrong_row_ends_the_waiting() -> None:
    assert find_wrong_row(WAITING, WRONG) == Change(
        before=WAITING,
        after=Card(REF, revision=2, capture=C1, window_date=JAN_1, status="CAPTURED"),
    )


def test_a_wrong_row_for_an_overdue_payment_closes_its_exception() -> None:
    assert find_wrong_row(OVERDUE, WRONG) == Change(
        before=OVERDUE,
        after=Card(REF, revision=3, capture=C1, window_date=JAN_1, status="CAPTURED"),
        closes=Closing(missing_in_settlement(C1), closed_by=Evidence("w9", "r1")),
    )


def test_a_waiting_payment_becomes_overdue_with_an_exception() -> None:
    assert flag_overdue(WAITING) == Change(
        before=WAITING,
        after=Card(
            REF,
            revision=2,
            capture=C1,
            window_date=JAN_1,
            status="CAPTURED",
            awaiting=Awaiting.OVERDUE,
        ),
        opens=missing_in_settlement(C1),
    )


def test_a_payment_paid_after_it_was_flagged_closes_its_exception() -> None:
    waiting = capture_payment(Card(REF), C1, JAN_1, has_rows=False).after
    overdue = flag_overdue(waiting)
    assert overdue.opens == missing_in_settlement(C1)
    late = replace(R1, window_id="w9")
    settled = settle(overdue.after, Match(C1, late))
    assert settled.closes == Closing(missing_in_settlement(C1), late.evidence)
    assert (settled.after.status, settled.after.awaiting) == ("SETTLED", None)
    assert settled.after.revision == 3


def test_only_a_waiting_payment_has_a_date_on_the_waiting_list() -> None:
    assert WAITING.waiting_date == JAN_1
    assert [c.waiting_date for c in (NEW, NOTED, OVERDUE, UNSETTLED, SETTLED)] == [None] * 5


def _capture(card: Card) -> Change:
    return capture_payment(card, C1, JAN_1, has_rows=False)


def _note(card: Card) -> Change:
    return note_window(card, "w9")


def _settle(card: Card) -> Change:
    return settle(card, Match(C1, LATE))


def _settle_another_capture(card: Card) -> Change:
    return settle(card, Match(replace(C1, window_id="w2"), LATE))


def _find_wrong_row(card: Card) -> Change:
    return find_wrong_row(card, WRONG)


@pytest.mark.parametrize(
    ("step", "card", "state"),
    [
        pytest.param(_capture, WAITING, "CAPTURED and waiting", id="capture-waiting"),
        pytest.param(_capture, OVERDUE, "CAPTURED and overdue", id="capture-overdue"),
        pytest.param(_capture, UNSETTLED, "CAPTURED", id="capture-unsettled"),
        pytest.param(_capture, SETTLED, "SETTLED", id="capture-settled"),
        pytest.param(_note, WAITING, "CAPTURED and waiting", id="note-waiting"),
        pytest.param(_note, OVERDUE, "CAPTURED and overdue", id="note-overdue"),
        pytest.param(_note, UNSETTLED, "CAPTURED", id="note-unsettled"),
        pytest.param(_note, SETTLED, "SETTLED", id="note-settled"),
        pytest.param(_settle, NEW, "not captured", id="settle-new"),
        pytest.param(_settle, NOTED, "not captured", id="settle-noted"),
        pytest.param(_settle, SETTLED, "SETTLED", id="settle-settled"),
        pytest.param(
            _settle_another_capture, WAITING, "CAPTURED and waiting", id="settle-another-capture"
        ),
        pytest.param(_find_wrong_row, NEW, "not captured", id="wrong-row-new"),
        pytest.param(_find_wrong_row, NOTED, "not captured", id="wrong-row-noted"),
        pytest.param(_find_wrong_row, UNSETTLED, "CAPTURED", id="wrong-row-unsettled"),
        pytest.param(_find_wrong_row, SETTLED, "SETTLED", id="wrong-row-settled"),
        pytest.param(flag_overdue, NEW, "not captured", id="flag-new"),
        pytest.param(flag_overdue, NOTED, "not captured", id="flag-noted"),
        pytest.param(flag_overdue, OVERDUE, "CAPTURED and overdue", id="flag-overdue"),
        pytest.param(flag_overdue, UNSETTLED, "CAPTURED", id="flag-unsettled"),
        pytest.param(flag_overdue, SETTLED, "SETTLED", id="flag-settled"),
    ],
)
def test_a_step_that_the_card_does_not_allow_is_a_conflict(
    step: Callable[[Card], Change], card: Card, state: str
) -> None:
    with pytest.raises(PostingConflict, match=f"^{REF} is {state}: "):
        step(card)


@pytest.mark.parametrize("card", [NEW, WAITING], ids=["new", "captured"])
def test_the_capture_of_another_payment_does_not_go_on_a_card(card: Card) -> None:
    other = replace(C1, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match=f"{make_ref(2)}.*{REF}"):
        capture_payment(card, other, JAN_1, has_rows=False)


@pytest.mark.parametrize("card", [NEW, WAITING, OVERDUE], ids=["new", "waiting", "overdue"])
def test_the_row_of_another_payment_does_not_end_the_waiting(card: Card) -> None:
    other = replace(WRONG, payment_ref=make_ref(2))
    with pytest.raises(ValueError, match=f"{make_ref(2)}.*{REF}"):
        find_wrong_row(card, other)
