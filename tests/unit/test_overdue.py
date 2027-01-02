"""A payment is overdue after 7 days without a payout, whichever comes first: its window or the day.

On in-memory stores. Each test takes windows and day messages in the order it gives them.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from itertools import permutations

import pytest

from domain.models.errors import PostingConflict
from domain.models.events import DayStarted, PaymentCaptured, SettlementRow, WindowClosed
from domain.models.facts import Fact
from domain.models.matching import (
    ReasonCode,
    ReconException,
    missing_in_ledger,
    missing_in_settlement,
)
from domain.models.messages import OutgoingMessage
from domain.models.parts import Part
from domain.models.payments import Awaiting, Closing
from domain.models.refs import make_ref
from domain.models.waiting import SECTIONS, WAITING_DAYS, Section, section_of
from domain.ports.queues import MessageSender
from domain.services.flag_payment import FlagPayment
from domain.services.flag_section import FlagSection
from domain.services.start_day_in_sections import StartDayInSections
from tests.assembly import close_window, post_facts, post_part, start_day
from tests.fakes import (
    ForgetfulLedger,
    InMemoryCalendar,
    InMemoryLedger,
    Interrupted,
    InterruptedLedger,
    RecordingSender,
    RefusingLedger,
    contents,
    open_result,
    stored,
)
from tests.overtaking import Action, OvertakenCalendar, OvertakenLedger, Turns, overtaken_runs

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)
JAN_8 = date(2027, 1, 8)


@dataclass(frozen=True)
class Window:
    day: date
    facts: Sequence[Fact]


type Step = Window | DayStarted

C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w12", REF, 1000, 30, 970, "USD")
WRONG_ROW = replace(R1, window_id="w13", gross_minor=1100, net_minor=1070)

SALE_OF_JAN_1 = Window(JAN_1, [C1])
PAYOUT_OF_JAN_12 = Window(date(2027, 1, 12), [R1])
WRONG_PAYOUT_OF_JAN_13 = Window(date(2027, 1, 13), [WRONG_ROW])
DAY_JAN_7 = DayStarted(date(2027, 1, 7))
DAY_JAN_8 = DayStarted(JAN_8)
DAY_FEB_1 = DayStarted(date(2027, 2, 1))

FLAGGED = missing_in_settlement(C1)


def sales(count: int) -> list[PaymentCaptured]:
    """Payments of the window `w1`, each with a reference of its own."""
    return [replace(C1, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(count)]


def take(
    ledger: InMemoryLedger,
    calendar: InMemoryCalendar,
    *steps: Step,
    waiting_days: int = WAITING_DAYS,
) -> None:
    """Post the windows and start the days, one after the other on one thread."""
    for step in steps:
        if isinstance(step, DayStarted):
            start_day(ledger, calendar, workers=1, waiting_days=waiting_days)(step)
        else:
            captures = [fact for fact in step.facts if isinstance(fact, PaymentCaptured)]
            rows = [fact for fact in step.facts if isinstance(fact, SettlementRow)]
            post = post_facts(ledger, workers=1, calendar=calendar, waiting_days=waiting_days)
            post(captures, rows, step.day)


def after(*steps: Step, waiting_days: int = WAITING_DAYS) -> InMemoryLedger:
    ledger = InMemoryLedger()
    take(ledger, InMemoryCalendar(), *steps, waiting_days=waiting_days)
    return ledger


# The seven days


def test_a_payment_is_flagged_on_the_seventh_day() -> None:
    ledger, calendar = InMemoryLedger(), InMemoryCalendar()
    take(ledger, calendar, SALE_OF_JAN_1, DAY_JAN_7)
    assert ledger.exceptions() == []
    assert ledger.waiting() == {(JAN_1, REF)}

    take(ledger, calendar, DAY_JAN_8)

    assert ledger.exceptions() == [FLAGGED]
    assert ledger.waiting() == set()
    assert ledger.card(REF).awaiting is Awaiting.OVERDUE
    assert ledger.payment_statuses() == {REF: "CAPTURED"}


@pytest.mark.parametrize("order", list(permutations([SALE_OF_JAN_1, PAYOUT_OF_JAN_12, DAY_JAN_8])))
def test_a_late_payout_settles_a_flagged_payment(order: Sequence[Step]) -> None:
    ledger = after(*order)

    assert ledger.payment_statuses() == {REF: "SETTLED"}
    assert ledger.exceptions() == []
    assert ledger.waiting() == set()
    # Only a payment that was posted, and whose day had come, was flagged before the payout.
    if order[2] is PAYOUT_OF_JAN_12:
        assert ledger.closed_exceptions() == [Closing(FLAGGED, closed_by=R1.evidence)]
    elif order.index(PAYOUT_OF_JAN_12) < order.index(SALE_OF_JAN_1):
        unknown = missing_in_ledger(R1)
        assert ledger.closed_exceptions() == [Closing(unknown, closed_by=C1.evidence)]
    else:
        assert ledger.closed_exceptions() == []


@pytest.mark.parametrize(
    "order", list(permutations([SALE_OF_JAN_1, WRONG_PAYOUT_OF_JAN_13, DAY_JAN_8]))
)
def test_a_wrong_payout_is_the_only_open_exception_of_a_payment(order: Sequence[Step]) -> None:
    ledger = after(*order)

    evidence = (C1.evidence, WRONG_ROW.evidence)
    assert ledger.exceptions() == [ReconException("w13", ReasonCode.AMOUNT_MISMATCH, evidence)]
    assert ledger.payment_statuses() == {REF: "CAPTURED"}
    assert ledger.waiting() == set()
    if order[2] is WRONG_PAYOUT_OF_JAN_13:
        assert ledger.closed_exceptions() == [Closing(FLAGGED, closed_by=WRONG_ROW.evidence)]


def test_only_what_has_waited_long_enough_is_flagged() -> None:
    first, second, third = sales(3)
    ledger = after(
        Window(date(2026, 12, 31), [first]),
        Window(JAN_1, [replace(second, window_id="w2")]),
        Window(date(2027, 1, 2), [replace(third, window_id="w3")]),
        DAY_JAN_8,
    )
    assert {e.window_id for e in ledger.exceptions()} == {"w1", "w2"}
    assert ledger.waiting() == {(date(2027, 1, 2), third.payment_ref)}


# Day messages that repeat, come late or do not come


@pytest.mark.parametrize("day", [DAY_JAN_7, DAY_JAN_8])
def test_an_older_or_repeated_day_changes_nothing(day: DayStarted) -> None:
    ledger, calendar = InMemoryLedger(), InMemoryCalendar()
    second = replace(C1, event_id="c2", window_id="w2", payment_ref=make_ref(2))
    take(ledger, calendar, SALE_OF_JAN_1, Window(date(2027, 1, 2), [second]), DAY_JAN_8)
    before = contents(ledger)

    take(ledger, calendar, day)

    assert contents(ledger) == before
    assert calendar.latest() == JAN_8


def test_a_missed_day_is_made_up_for_by_the_next() -> None:
    ledger = after(SALE_OF_JAN_1, DAY_JAN_7, DAY_FEB_1)
    assert ledger.exceptions() == [FLAGGED]
    assert ledger.waiting() == set()


# Windows that are posted late


def test_a_window_uploaded_weeks_late_is_flagged_when_it_is_posted() -> None:
    ledger = after(DAY_FEB_1, SALE_OF_JAN_1)
    assert ledger.exceptions() == [FLAGGED]
    assert ledger.waiting() == set()
    assert ledger.card(REF).awaiting is Awaiting.OVERDUE


@pytest.mark.parametrize(("day", "waits"), [(DAY_JAN_7, True), (DAY_JAN_8, False)])
def test_a_window_is_late_from_the_seventh_day_on(day: DayStarted, waits: bool) -> None:
    ledger = after(day, SALE_OF_JAN_1)
    assert ledger.waiting() == ({(JAN_1, REF)} if waits else set())
    assert ledger.exceptions() == ([] if waits else [FLAGGED])


def test_a_late_window_flags_only_its_payments_without_a_row() -> None:
    unpaid, paid, wrongly_paid = sales(3)
    row = replace(R1, window_id="w1", payment_ref=paid.payment_ref)
    wrong = replace(row, event_id="r2", payment_ref=wrongly_paid.payment_ref, fee_minor=40)
    wrong = replace(wrong, net_minor=960)
    garbled = replace(row, event_id="r3", payment_ref="n/a")

    ledger = after(DAY_FEB_1, Window(JAN_1, [unpaid, paid, wrongly_paid, row, wrong, garbled]))

    assert ledger.payment_statuses() == {
        unpaid.payment_ref: "CAPTURED",
        paid.payment_ref: "SETTLED",
        wrongly_paid.payment_ref: "CAPTURED",
    }
    assert set(ledger.exceptions()) == {
        missing_in_settlement(unpaid),
        ReconException("w1", ReasonCode.FEE_MISMATCH, (wrongly_paid.evidence, wrong.evidence)),
        ReconException("w1", ReasonCode.GARBLED_REFERENCE, (garbled.evidence,)),
    }
    assert ledger.waiting() == set()


def test_a_second_capture_does_not_make_the_first_overdue() -> None:
    first = replace(C1, window_id="w20")
    day = DayStarted(date(2027, 1, 21))
    ledger = after(Window(date(2027, 1, 20), [first]), day, SALE_OF_JAN_1)

    evidence = (C1.evidence, first.evidence)
    assert ledger.exceptions() == [ReconException("w1", ReasonCode.DUPLICATE_CAPTURE, evidence)]
    assert ledger.waiting() == {(date(2027, 1, 20), REF)}


def test_a_window_in_time_does_not_look_at_its_payments_again() -> None:
    turns = Turns()
    ledger, calendar = OvertakenLedger(turns), OvertakenCalendar(turns)
    calendar.advance(DAY_JAN_7.day)
    turns.calls = 0
    take(ledger, calendar, Window(JAN_1, sales(5)))
    # A write for each payment, and one look at the day.
    assert turns.calls == 6


# Another number of days


@pytest.mark.parametrize("window_first", [True, False])
def test_the_number_of_days_is_a_setting(window_first: bool) -> None:
    for day, waits in ((date(2027, 1, 10), True), (date(2027, 1, 11), False)):
        steps: list[Step] = [SALE_OF_JAN_1, DayStarted(day)]
        ledger = after(*steps if window_first else reversed(steps), waiting_days=10)
        assert ledger.waiting() == ({(JAN_1, REF)} if waits else set())
        assert ledger.exceptions() == ([] if waits else [FLAGGED])


# Sections


def test_a_section_flags_its_own_payments_only() -> None:
    captures = sales(100)
    ledger = after(Window(JAN_1, captures))
    FlagSection(ledger, FlagPayment(ledger))(Section(JAN_8, 3))

    in_section = {c.payment_ref for c in captures if section_of(c.payment_ref) == 3}
    assert 0 < len(in_section) < 20
    assert {e.evidence for e in ledger.exceptions()} == {
        (c.evidence,) for c in captures if c.payment_ref in in_section
    }
    others = {c.payment_ref for c in captures} - in_section
    assert ledger.waiting() == {(JAN_1, ref) for ref in others}


@pytest.mark.parametrize("index", [-1, SECTIONS])
def test_there_is_no_section_outside_the_list(index: int) -> None:
    with pytest.raises(ValueError, match=f"index must be between 0 and 15: {index}"):
        Section(JAN_8, index)


# Stops


def test_an_interrupted_day_continues_where_it_stopped() -> None:
    count = 20
    whole = after(Window(JAN_1, sales(count)), DAY_JAN_8)
    assert len(whole.exceptions()) == count

    for flagged in range(count):
        ledger, calendar = InterruptedLedger(stop_at=count + flagged + 1), InMemoryCalendar()
        take(ledger, calendar, Window(JAN_1, sales(count)))
        with pytest.raises(Interrupted):
            take(ledger, calendar, DAY_JAN_8)
        assert (len(ledger.exceptions()), len(ledger.waiting())) == (flagged, count - flagged)

        take(ledger, calendar, DAY_JAN_8)
        assert contents(ledger) == contents(whole)
        # Only what was left to flag was written.
        assert ledger.writes - ledger.stop_at == count - flagged


def test_a_part_is_not_recorded_as_posted_before_its_late_payments_are_flagged() -> None:
    count, part = 5, Part("w1", 0, 1)
    for stop_at in range(1, 2 * count + 1):
        facts, ledger = stored(sales(count)), InterruptedLedger(stop_at)
        calendar = InMemoryCalendar()
        facts.mark_closed(WindowClosed("close", "w1", count, 0, JAN_1))
        calendar.advance(DAY_FEB_1.day)
        post = post_part(facts, ledger, workers=1, calendar=calendar)
        with pytest.raises(Interrupted):
            post(part)
        assert facts.posted_parts("w1") == set()

        post(part)

        assert facts.posted_parts("w1") == {part}
        assert set(ledger.exceptions()) == set(map(missing_in_settlement, sales(count)))
        assert ledger.waiting() == set()


def test_a_window_is_not_recorded_as_posted_before_its_late_payments_are_flagged() -> None:
    count = 5
    for stop_at in range(1, 2 * count + 1):
        facts, ledger = stored(sales(count)), InterruptedLedger(stop_at)
        calendar = InMemoryCalendar()
        calendar.advance(DAY_FEB_1.day)
        event = WindowClosed("close", "w1", count, 0, JAN_1)
        close = close_window(facts, ledger, workers=1, calendar=calendar)
        with pytest.raises(Interrupted):
            close(event)
        assert facts.posted_parts("w1") == set()

        assert close(event) is True

        assert facts.posted_parts("w1") == {Part("w1", 0, 1)}
        assert set(ledger.exceptions()) == set(map(missing_in_settlement, sales(count)))


def test_a_flag_whose_answer_is_lost_is_written_once() -> None:
    ledger, calendar = ForgetfulLedger(), InMemoryCalendar()
    take(ledger, calendar, SALE_OF_JAN_1)
    ledger.forgets = True
    take(ledger, calendar, DAY_JAN_8)
    assert not ledger.forgets

    assert ledger.exceptions() == [FLAGGED]
    assert contents(ledger) == contents(after(SALE_OF_JAN_1, DAY_JAN_8))


def test_a_flag_that_is_refused_for_no_reason_is_a_conflict_and_not_a_loop() -> None:
    ledger, calendar = RefusingLedger(REF), InMemoryCalendar()
    ledger.refuses = False
    take(ledger, calendar, SALE_OF_JAN_1)
    ledger.refuses = True
    before = contents(ledger)
    with pytest.raises(PostingConflict, match=REF):
        take(ledger, calendar, DAY_JAN_8)
    assert contents(ledger) == before


# Races. Every history below gives one result in any order.


def action(step: Step) -> Action:
    return lambda ledger, calendar: take(ledger, calendar, step)


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([SALE_OF_JAN_1, DAY_JAN_8], id="unpaid"),
        pytest.param([SALE_OF_JAN_1, DAY_JAN_7, DAY_JAN_8], id="unpaid-on-two-days"),
        pytest.param([SALE_OF_JAN_1, PAYOUT_OF_JAN_12, DAY_JAN_8], id="paid-late"),
        pytest.param([SALE_OF_JAN_1, WRONG_PAYOUT_OF_JAN_13, DAY_JAN_8], id="paid-wrongly"),
        pytest.param(
            [SALE_OF_JAN_1, WRONG_PAYOUT_OF_JAN_13, PAYOUT_OF_JAN_12, DAY_JAN_8],
            id="paid-wrongly-and-late",
        ),
    ],
)
def test_a_day_and_a_window_can_overtake_each_other_at_any_call(steps: Sequence[Step]) -> None:
    """The day message stores its date and then reads the waiting list. A window writes the list and
    then reads the date. If either did it the other way round, a payment would be missed by both.
    """
    in_turn = open_result(after(*steps))
    for ledger in overtaken_runs([action(step) for step in steps]):
        assert open_result(ledger) == in_turn


# A day message for a worker with a time limit


SECTION_MESSAGES = [
    json.dumps({"day": "2027-01-08", "index": index, "type": "waiting_section"})
    for index in range(16)
]


def test_a_day_in_sections_sends_one_message_for_each_section() -> None:
    calendar, sections = InMemoryCalendar(), RecordingSender()
    StartDayInSections(calendar, sections)(DAY_JAN_8)
    # Nothing but the section itself: no delay and no attributes.
    assert sections.messages == [OutgoingMessage(body) for body in SECTION_MESSAGES]
    assert calendar.latest() == JAN_8


def test_the_day_is_stored_before_any_section_is_sent() -> None:
    class Unreachable(MessageSender):
        def send(self, messages: Iterable[OutgoingMessage]) -> None:
            raise ConnectionError("no answer from the queue")

    calendar = InMemoryCalendar()
    with pytest.raises(ConnectionError):
        StartDayInSections(calendar, Unreachable())(DAY_JAN_8)
    assert calendar.latest() == JAN_8
