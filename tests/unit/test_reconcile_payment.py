"""What the windows say about one payment gives one result, whichever comes first.

Each window is a list of facts. The windows are posted one after the other, on the in-memory ledger.
"""

from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import date
from itertools import permutations

import pytest

from domain.models.errors import PostingConflict
from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.facts import Fact
from domain.models.journal import capture_entry, settlement_entry
from domain.models.matching import Match, ReasonCode, ReconException, missing_in_settlement
from domain.models.payments import Awaiting, CaseRef, Closing, flag_overdue, settle_in_case
from domain.models.refs import make_ref
from tests.assembly import post_facts
from tests.comparing import check_accounts
from tests.fakes import (
    ForgetfulLedger,
    InMemoryLedger,
    Interrupted,
    InterruptedLedger,
    RefusingLedger,
    contents,
    open_result,
)
from tests.overtaking import Action, overtaken_runs

REF = make_ref(1)
JAN_1 = date(2027, 1, 1)

C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w2", REF, 1000, 30, 970, "USD")
WRONG_ROW = replace(R1, event_id="wrong", gross_minor=1100, net_minor=1070)
RIGHT_ROW = replace(R1, window_id="w3", event_id="right")

type Window = Sequence[Fact]

SALE: Window = [C1]
WRONG: Window = [WRONG_ROW]
RIGHT: Window = [RIGHT_ROW]


def post(ledger: InMemoryLedger, *windows: Window) -> None:
    """Post the windows one after the other, all with the same date."""
    for facts in windows:
        captures = [fact for fact in facts if isinstance(fact, PaymentCaptured)]
        rows = [fact for fact in facts if isinstance(fact, SettlementRow)]
        post_facts(ledger, workers=1)(captures, rows, JAN_1)


def check(
    ledger: InMemoryLedger,
    entries: Iterable[object],
    statuses: dict[str, str],
    exceptions: Iterable[ReconException] = (),
    waiting: Iterable[str] = (),
) -> None:
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == list(entries)
    assert ledger.payment_statuses() == statuses
    by_id = sorted(ledger.exceptions(), key=lambda e: e.exception_id)
    assert by_id == sorted(exceptions, key=lambda e: e.exception_id)
    assert ledger.waiting() == {(JAN_1, ref) for ref in waiting}


def orders(*windows: Window) -> pytest.MarkDecorator:
    """Run the test with the windows in every order."""
    return pytest.mark.parametrize("order", list(permutations(windows)))


# The table under "Rules" in the design


def test_a_sale_without_a_payout_waits_and_is_not_an_exception() -> None:
    ledger = InMemoryLedger()
    post(ledger, SALE)
    check(ledger, [capture_entry(C1)], {REF: "CAPTURED"}, waiting=[REF])


@orders(SALE, [R1])
def test_a_payout_in_another_window_settles_the_sale(order: Sequence[Window]) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    check(ledger, [capture_entry(C1), settlement_entry(Match(C1, R1))], {REF: "SETTLED"})


@pytest.mark.parametrize(
    ("payout", "status", "exceptions"),
    [
        pytest.param([R1], "SETTLED", [], id="correct"),
        pytest.param(
            WRONG,
            "CAPTURED",
            [ReconException("w2", ReasonCode.AMOUNT_MISMATCH, (C1.evidence, WRONG_ROW.evidence))],
            id="wrong",
        ),
    ],
)
def test_a_payout_ends_the_exception_of_an_overdue_payment(
    payout: Window, status: str, exceptions: list[ReconException]
) -> None:
    ledger = InMemoryLedger()
    post(ledger, SALE)
    assert ledger.apply(flag_overdue(ledger.card(REF)))
    overdue = ReconException("w1", ReasonCode.MISSING_IN_SETTLEMENT, (C1.evidence,))
    assert ledger.exceptions() == [overdue]

    post(ledger, payout)

    assert ledger.payment_statuses() == {REF: status}
    assert ledger.exceptions() == exceptions
    assert ledger.closed_exceptions() == [Closing(overdue, closed_by=payout[0].evidence)]


def test_a_row_is_missing_in_the_ledger_until_its_capture_comes() -> None:
    ledger = InMemoryLedger()
    missing = ReconException("w2", ReasonCode.MISSING_IN_LEDGER, (R1.evidence,))
    post(ledger, [R1])
    check(ledger, [], {}, [missing])

    post(ledger, SALE)

    check(ledger, [capture_entry(C1), settlement_entry(Match(C1, R1))], {REF: "SETTLED"})
    assert ledger.closed_exceptions() == [Closing(missing, closed_by=C1.evidence)]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (replace(R1, gross_minor=1100, net_minor=1070), ReasonCode.AMOUNT_MISMATCH),
        (replace(R1, fee_minor=40, net_minor=960), ReasonCode.FEE_MISMATCH),
        (replace(R1, currency="EUR"), ReasonCode.CURRENCY_MISMATCH),
    ],
    ids=["amount", "fee", "currency"],
)
@pytest.mark.parametrize("sale_first", [True, False])
def test_a_wrong_payout_is_one_exception_and_ends_the_waiting(
    row: SettlementRow, reason: ReasonCode, sale_first: bool
) -> None:
    ledger = InMemoryLedger()
    post(ledger, *([SALE, [row]] if sale_first else [[row], SALE]))
    exception = ReconException("w2", reason, (C1.evidence, row.evidence))
    check(ledger, [capture_entry(C1)], {REF: "CAPTURED"}, [exception])


@orders(SALE, WRONG, RIGHT)
def test_a_wrong_payout_stays_open_and_a_correct_one_settles(order: Sequence[Window]) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    check(
        ledger,
        [capture_entry(C1), settlement_entry(Match(C1, RIGHT_ROW))],
        {REF: "SETTLED"},
        [ReconException("w2", ReasonCode.AMOUNT_MISMATCH, (C1.evidence, WRONG_ROW.evidence))],
    )


@pytest.mark.parametrize(
    ("order", "settling", "extra"),
    [
        pytest.param([SALE, [R1], RIGHT], R1, RIGHT_ROW, id="sale-w2-w3"),
        pytest.param([SALE, RIGHT, [R1]], RIGHT_ROW, R1, id="sale-w3-w2"),
        pytest.param([[R1], SALE, RIGHT], R1, RIGHT_ROW, id="w2-sale-w3"),
        pytest.param([RIGHT, SALE, [R1]], RIGHT_ROW, R1, id="w3-sale-w2"),
        # Both are known when the sale comes, and are decided in the order of their window IDs.
        pytest.param([[R1], RIGHT, SALE], R1, RIGHT_ROW, id="w2-w3-sale"),
        pytest.param([RIGHT, [R1], SALE], R1, RIGHT_ROW, id="w3-w2-sale"),
    ],
)
def test_the_first_of_two_correct_payouts_settles_and_the_other_is_a_duplicate(
    order: Sequence[Window], settling: SettlementRow, extra: SettlementRow
) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    check(
        ledger,
        [capture_entry(C1), settlement_entry(Match(C1, settling))],
        {REF: "SETTLED"},
        [
            ReconException(
                extra.window_id, ReasonCode.DUPLICATE_ROW, (settling.evidence, extra.evidence)
            )
        ],
    )


C2 = replace(C1, event_id="c2", window_id="w4", amount_minor=2000)


@pytest.mark.parametrize(
    ("order", "posted", "refused"),
    [
        pytest.param([SALE, [C2]], C1, C2, id="w1-first"),
        pytest.param([[C2], SALE], C2, C1, id="w4-first"),
    ],
)
def test_the_first_of_two_captures_counts_and_the_other_is_a_duplicate(
    order: Sequence[Window], posted: PaymentCaptured, refused: PaymentCaptured
) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    check(
        ledger,
        [capture_entry(posted)],
        {REF: "CAPTURED"},
        [
            ReconException(
                refused.window_id, ReasonCode.DUPLICATE_CAPTURE, (C1.evidence, C2.evidence)
            )
        ],
        waiting=[REF],
    )


def test_the_rows_of_a_second_capture_are_compared_with_the_first() -> None:
    fits_c1 = replace(R1, window_id="w4")
    fits_c2 = replace(fits_c1, event_id="r2", gross_minor=2000, net_minor=1970)
    duplicate = ReconException("w4", ReasonCode.DUPLICATE_CAPTURE, (C1.evidence, C2.evidence))

    settled = InMemoryLedger()
    post(settled, SALE, [C2, fits_c1])
    check(
        settled,
        [capture_entry(C1), settlement_entry(Match(C1, fits_c1))],
        {REF: "SETTLED"},
        [duplicate],
    )

    unsettled = InMemoryLedger()
    post(unsettled, SALE, [C2, fits_c2])
    mismatch = ReconException("w4", ReasonCode.AMOUNT_MISMATCH, (C1.evidence, fits_c2.evidence))
    check(unsettled, [capture_entry(C1)], {REF: "CAPTURED"}, [duplicate, mismatch])


def test_a_second_capture_does_not_stop_its_window() -> None:
    clean = replace(C2, event_id="c3", payment_ref=make_ref(2))
    paid = SettlementRow("r3", "w4", make_ref(2), 2000, 30, 1970, "USD")
    ledger = InMemoryLedger()
    post(ledger, SALE, [C2, clean, paid])
    check(
        ledger,
        [capture_entry(C1), capture_entry(clean), settlement_entry(Match(clean, paid))],
        {REF: "CAPTURED", make_ref(2): "SETTLED"},
        [ReconException("w4", ReasonCode.DUPLICATE_CAPTURE, (C1.evidence, C2.evidence))],
        waiting=[REF],
    )


# The rules inside one window, when the capture is in another


@orders(SALE, [R1, replace(WRONG_ROW, event_id="r2")], RIGHT)
def test_rows_of_one_window_that_differ_settle_nothing(order: Sequence[Window]) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    evidence = (C1.evidence, R1.evidence, Evidence("w2", "r2"))
    check(
        ledger,
        [capture_entry(C1), settlement_entry(Match(C1, RIGHT_ROW))],
        {REF: "SETTLED"},
        [ReconException("w2", ReasonCode.DUPLICATE_ROW, evidence)],
    )


@orders(SALE, [R1, replace(R1, event_id="r2")])
def test_a_row_that_is_repeated_in_its_window_settles_once(order: Sequence[Window]) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    check(
        ledger,
        [capture_entry(C1), settlement_entry(Match(C1, R1))],
        {REF: "SETTLED"},
        [ReconException("w2", ReasonCode.DUPLICATE_ROW, (R1.evidence, Evidence("w2", "r2")))],
    )


@orders([C1, replace(C1, event_id="c9"), replace(R1, window_id="w1")], [R1])
def test_captures_that_share_a_reference_in_their_window_post_nothing(
    order: Sequence[Window],
) -> None:
    ledger = InMemoryLedger()
    post(ledger, *order)
    evidence = (C1.evidence, Evidence("w1", "c9"), Evidence("w1", "r1"))
    check(
        ledger,
        [],
        {},
        [
            ReconException("w1", ReasonCode.DUPLICATE_CAPTURE, evidence),
            ReconException("w2", ReasonCode.MISSING_IN_LEDGER, (R1.evidence,)),
        ],
    )


def test_each_row_with_a_garbled_reference_is_an_exception_of_its_own() -> None:
    garbled = [replace(R1, payment_ref="PAY-1", event_id=id) for id in ("r1", "r2")]
    ledger = InMemoryLedger()
    post(ledger, garbled)
    check(
        ledger,
        [],
        {},
        [ReconException("w2", ReasonCode.GARBLED_REFERENCE, (row.evidence,)) for row in garbled],
    )
    assert ledger.cards() == []


# Rows that look like others


def test_a_row_numbered_like_that_of_another_window_is_a_second_payout() -> None:
    ledger = InMemoryLedger()
    post(ledger, SALE, [R1], [replace(R1, window_id="w3")])
    [exception] = ledger.exceptions()
    assert exception.reason is ReasonCode.DUPLICATE_ROW
    assert exception.evidence == (Evidence("w2", "r1"), Evidence("w3", "r1"))
    assert ledger.payment_statuses() == {REF: "SETTLED"}


def test_a_refund_line_after_the_settlement_is_an_exception() -> None:
    refund = SettlementRow("r2", "w3", REF, -1000, 0, -1000, "USD")
    ledger = InMemoryLedger()
    post(ledger, SALE, [R1], [refund])
    check(
        ledger,
        [capture_entry(C1), settlement_entry(Match(C1, R1))],
        {REF: "SETTLED"},
        [ReconException("w3", ReasonCode.AMOUNT_MISMATCH, (C1.evidence, refund.evidence))],
    )


# After an approval has settled the payment with a row that could not do so by itself

WRONG_FEE = replace(R1, event_id="fee", fee_minor=40, net_minor=960)
GARBLED_ROW = replace(R1, event_id="garbled", payment_ref="PAY-0000000001-96")
WAITING, OVERDUE = Awaiting.WAITING, Awaiting.OVERDUE
CASES = pytest.mark.parametrize(
    # The write before which posting stops, if it does, and how the approval finds the sale.
    ("windows", "stop_at", "awaiting"),
    [
        pytest.param([SALE, [WRONG_FEE]], 0, None, id="fee"),
        pytest.param([[WRONG_FEE], SALE], 0, None, id="fee-before-the-sale"),
        pytest.param([[C1, replace(WRONG_FEE, window_id="w1")]], 0, None, id="fee-in-one-window"),
        # The exception is there, but the card does not know of the row yet.
        pytest.param([SALE, [WRONG_FEE]], 3, WAITING, id="fee-stopped"),
        pytest.param([SALE, [WRONG_FEE]], 3, OVERDUE, id="fee-stopped-and-overdue"),
        pytest.param([SALE, [GARBLED_ROW]], 0, WAITING, id="garbled"),
        pytest.param([[GARBLED_ROW], SALE], 0, WAITING, id="garbled-before-the-sale"),
        pytest.param([SALE, [GARBLED_ROW]], 0, OVERDUE, id="garbled-and-overdue"),
    ],
)


def settled_by_case(
    windows: Sequence[Window], stop_at: int, awaiting: Awaiting | None
) -> tuple[InMemoryLedger, Evidence]:
    """The ledger after case 7 has settled the sale, and the row that it did so with."""
    ledger = InterruptedLedger(stop_at)
    with pytest.raises(Interrupted) if stop_at else nullcontext():
        post(ledger, *windows)
    overdue = awaiting is OVERDUE
    if overdue:
        assert ledger.apply(flag_overdue(ledger.card(REF)))
    card = ledger.card(REF)
    assert card.awaiting is awaiting
    [row] = [fact for facts in windows for fact in facts if isinstance(fact, SettlementRow)]
    [exception] = [e for e in ledger.exceptions() if row.evidence in e.evidence]
    assert ledger.apply(settle_in_case(card, C1, row, exception, CaseRef(7)))

    settlement = settlement_entry(Match(C1, replace(row, payment_ref=REF)))
    check(ledger, [capture_entry(C1), settlement], {REF: "SETTLED"})
    closed = [c.exception for c in ledger.closed_exceptions() if c.closed_by == CaseRef(7)]
    assert closed == [exception, *([missing_in_settlement(C1)] if overdue else [])]
    check_accounts(ledger)
    return ledger, row.evidence


@CASES
def test_posting_every_window_again_after_a_case_changes_nothing(
    windows: Sequence[Window], stop_at: int, awaiting: Awaiting | None
) -> None:
    ledger, _ = settled_by_case(windows, stop_at, awaiting)
    before = contents(ledger)
    for order in permutations(windows):
        post(ledger, *order)
        assert contents(ledger) == before


@CASES
def test_a_correct_payout_after_a_case_is_a_duplicate_of_its_row(
    windows: Sequence[Window], stop_at: int, awaiting: Awaiting | None
) -> None:
    ledger, settled_by = settled_by_case(windows, stop_at, awaiting)
    entries, card = ledger.entries(), ledger.card(REF)
    for _ in range(2):
        post(ledger, RIGHT)
        evidence = (settled_by, RIGHT_ROW.evidence)
        assert ledger.exceptions() == [ReconException("w3", ReasonCode.DUPLICATE_ROW, evidence)]
        assert (ledger.entries(), ledger.card(REF)) == (entries, card)
        check_accounts(ledger)


# Repeats, stops and races. Every history below gives one result in any order, so that a window can
# be set aside and come last.

HISTORIES = [
    pytest.param([SALE, [R1]], id="late-payout"),
    pytest.param([[R1], SALE], id="payout-before-the-sale"),
    pytest.param([[R1, replace(R1, event_id="r2")], SALE], id="repeated-row-before-the-sale"),
    pytest.param([SALE, WRONG, RIGHT], id="wrong-then-right"),
    pytest.param([WRONG, RIGHT, SALE], id="wrong-and-right-before-the-sale"),
    pytest.param([[C1, replace(R1, window_id="w1")], WRONG], id="paid-at-once-then-wrong"),
    pytest.param([WRONG, [C1, replace(R1, window_id="w1")]], id="wrong-then-paid-at-once"),
]


@pytest.mark.parametrize("windows", HISTORIES)
def test_posting_every_window_again_changes_nothing(windows: Sequence[Window]) -> None:
    ledger = InMemoryLedger()
    post(ledger, *windows)
    before = contents(ledger)
    for order in permutations(windows):
        post(ledger, *order)
        assert contents(ledger) == before


@pytest.mark.parametrize("windows", HISTORIES)
def test_a_window_stopped_at_any_write_can_be_posted_again(windows: Sequence[Window]) -> None:
    whole = InterruptedLedger(stop_at=0)
    post(whole, *windows)
    assert whole.writes > 1

    for stop_at in range(1, whole.writes + 1):
        ledger, stopped = InterruptedLedger(stop_at), 0
        for window in windows:
            try:
                post(ledger, window)
            except Interrupted:
                stopped += 1
                post(ledger, window)
        assert stopped == 1
        assert contents(ledger) == contents(whole)


@pytest.mark.parametrize(
    ("windows", "settlement"),
    [
        pytest.param([[C1, replace(R1, window_id="w1")]], 2, id="in-its-window"),
        # Before it come the noted window, its exception and the capture, which is refused once.
        pytest.param([[R1], SALE], 5, id="before-its-window"),
    ],
)
def test_a_payment_whose_row_is_there_never_waits(
    windows: Sequence[Window], settlement: int
) -> None:
    ledger = InterruptedLedger(stop_at=settlement)
    with pytest.raises(Interrupted):
        post(ledger, *windows)
    assert ledger.payment_statuses() == {REF: "CAPTURED"}
    assert ledger.waiting() == set()


def test_a_payment_waits_until_the_exception_for_its_wrong_payout_is_there() -> None:
    # The sale is the first write, then come the exception and the card.
    for stop_at, exceptions in ((2, 0), (3, 1)):
        ledger = InterruptedLedger(stop_at)
        with pytest.raises(Interrupted):
            post(ledger, SALE, WRONG)
        assert len(ledger.exceptions()) == exceptions
        assert ledger.waiting() == {(JAN_1, REF)}


@pytest.mark.parametrize("windows", HISTORIES)
def test_a_stopped_window_can_be_posted_again_after_the_others(windows: Sequence[Window]) -> None:
    whole = InterruptedLedger(stop_at=0)
    post(whole, *windows)

    for stop_at in range(1, whole.writes + 1):
        ledger, stopped = InterruptedLedger(stop_at), list[Window]()
        for window in windows:
            try:
                post(ledger, window)
            except Interrupted:
                stopped.append(window)
        post(ledger, *stopped)
        assert open_result(ledger) == open_result(whole)


def posting(windows: Sequence[Window]) -> list[Action]:
    """No day has started, so the calendar plays no part."""

    def action(window: Window) -> Action:
        return lambda ledger, calendar: post(ledger, window)

    return [action(window) for window in windows]


@pytest.mark.parametrize("windows", HISTORIES)
def test_a_window_can_be_overtaken_by_another_at_any_call(windows: Sequence[Window]) -> None:
    in_turn = InMemoryLedger()
    post(in_turn, *windows)
    for ledger in overtaken_runs(posting(windows)):
        assert open_result(ledger) == open_result(in_turn)


def test_payouts_that_overtake_each_other_settle_once() -> None:
    for ledger in overtaken_runs(posting([SALE, [R1], RIGHT])):
        assert ledger.payment_statuses() == {REF: "SETTLED"}
        assert ledger.waiting() == set()
        [exception] = ledger.exceptions()
        assert exception.reason is ReasonCode.DUPLICATE_ROW
        assert exception.evidence == (R1.evidence, RIGHT_ROW.evidence)
        # The one that the entry does not name is the one that the exception is about.
        [settlement] = [e for e in ledger.entries() if e.kind == "settlement"]
        settled_by = R1 if exception.window_id == "w3" else RIGHT_ROW
        assert settlement == settlement_entry(Match(C1, settled_by))


# One change of each kind, as the first that the last window makes

CHANGES = [
    pytest.param([], SALE, id="capture"),
    pytest.param([], [R1], id="noted-window"),
    pytest.param([SALE], [R1], id="settlement"),
    pytest.param([SALE], WRONG, id="wrong-row"),
]


@pytest.mark.parametrize(("earlier", "window"), CHANGES)
def test_a_change_that_was_written_but_looks_refused_is_not_taken_for_that_of_another(
    earlier: Sequence[Window], window: Window
) -> None:
    ledger, answered = ForgetfulLedger(), InMemoryLedger()
    post(ledger, *earlier)
    ledger.forgets = True
    post(ledger, window)
    assert not ledger.forgets

    post(answered, *earlier, window)
    assert contents(ledger) == contents(answered)


@pytest.mark.parametrize(("earlier", "window"), CHANGES)
def test_a_change_that_is_refused_for_no_reason_is_a_conflict_and_not_a_loop(
    earlier: Sequence[Window], window: Window
) -> None:
    ledger = RefusingLedger(REF)
    ledger.refuses = False
    post(ledger, *earlier)
    ledger.refuses = True
    before = ledger.cards(), ledger.entries()
    with pytest.raises(PostingConflict, match=REF):
        post(ledger, window)
    assert (ledger.cards(), ledger.entries()) == before
