import hashlib
import json
import random
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow
from domain.models.payment_match import (
    ExceptionReason,
    MatchDecision,
    PaymentFacts,
    PaymentMatch,
    ReconciliationException,
    WindowMatchResult,
    build_duplicate_row_exception,
    build_missing_in_ledger_exception,
    build_missing_in_settlement_exception,
    group_facts_by_payment,
    match_payment,
    match_window,
)
from domain.models.payment_ref import make_ref

Expected = list[tuple[ExceptionReason, tuple[str, ...]]]

REF = make_ref(1)
GARBLED_REF = REF[:-2] + ("11" if REF.endswith("10") else "10")

C1 = PaymentCapturedEvent("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")
R2 = replace(R1, event_id="r2")
R3 = replace(R1, event_id="r3")


def reported(result: WindowMatchResult) -> Expected:
    """The event IDs alone, as each result here comes from one window."""
    return sorted((e.reason, tuple(x.event_id for x in e.evidence)) for e in result.exceptions)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [replace(R1, payment_ref=GARBLED_REF)],
            [(ExceptionReason.GARBLED_REFERENCE, ("r1",))],
            id="garbled",
        ),
        pytest.param(
            [replace(R1, payment_ref=make_ref(2))],
            [(ExceptionReason.MISSING_IN_LEDGER, ("r1",))],
            id="unknown",
        ),
        pytest.param([], [], id="no-row"),
    ],
)
def test_a_capture_without_a_row_posts_and_waits(
    rows: list[SettlementRow], expected: Expected
) -> None:
    result = match_window([C1], rows)

    assert reported(result) == expected
    assert result.matches == ()
    assert result.postable_captures == (C1,)
    assert result.waiting == (C1,)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [replace(R1, currency="EUR")],
            [(ExceptionReason.CURRENCY_MISMATCH, ("c1", "r1"))],
            id="currency",
        ),
        pytest.param(
            [replace(R1, gross_minor=1100, net_minor=1070)],
            [(ExceptionReason.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="gross",
        ),
        pytest.param(
            [replace(R1, net_minor=960)],
            [(ExceptionReason.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="bad-net",
        ),
        pytest.param(
            [replace(R1, gross_minor=-1000, fee_minor=0, net_minor=-1000)],
            [(ExceptionReason.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="refund-line",
        ),
        pytest.param(
            [replace(R1, fee_minor=40, net_minor=960)],
            [(ExceptionReason.FEE_MISMATCH, ("c1", "r1"))],
            id="fee",
        ),
        pytest.param(
            [replace(R1, currency="EUR", gross_minor=1100)],
            [(ExceptionReason.CURRENCY_MISMATCH, ("c1", "r1"))],
            id="currency-before-amount",
        ),
        pytest.param(
            [replace(R1, gross_minor=1100, fee_minor=40, net_minor=1060)],
            [(ExceptionReason.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="amount-before-fee",
        ),
        pytest.param(
            [R1, replace(R2, fee_minor=40, net_minor=960)],
            [(ExceptionReason.DUPLICATE_ROW, ("c1", "r1", "r2"))],
            id="differing-rows",
        ),
        pytest.param(
            [R1, R2, replace(R3, currency="EUR")],
            [(ExceptionReason.DUPLICATE_ROW, ("c1", "r1", "r2", "r3"))],
            id="one-differing-row-taints-group",
        ),
    ],
)
def test_unsettleable_capture_still_posts(rows: list[SettlementRow], expected: Expected) -> None:
    result = match_window([C1], rows)

    assert reported(result) == expected
    assert result.matches == ()
    assert result.postable_captures == (C1,)
    assert result.waiting == ()


def test_clean_pair_matches() -> None:
    assert match_window([C1], [R1]) == WindowMatchResult((C1,), (PaymentMatch(C1, R1),), (), ())


def test_identical_rows_keep_the_lowest_event_id() -> None:
    result = match_window([C1], [R3, R2, R1])

    assert result.matches == (PaymentMatch(C1, R1),)
    assert result.postable_captures == (C1,)
    assert reported(result) == [
        (ExceptionReason.DUPLICATE_ROW, ("r1", "r2")),
        (ExceptionReason.DUPLICATE_ROW, ("r1", "r3")),
    ]


def test_kept_row_of_identical_rows_is_still_checked() -> None:
    result = match_window([C1], [replace(R1, currency="EUR"), replace(R2, currency="EUR")])

    assert result.matches == ()
    assert result.postable_captures == (C1,)
    assert reported(result) == [
        (ExceptionReason.CURRENCY_MISMATCH, ("c1", "r1")),
        (ExceptionReason.DUPLICATE_ROW, ("r1", "r2")),
    ]


@pytest.mark.parametrize(
    ("rows", "evidence"),
    [([R1, R2], ("c1", "c2", "r1", "r2")), ([], ("c1", "c2"))],
    ids=["with-rows", "without-rows"],
)
def test_duplicate_captures_never_post(
    rows: list[SettlementRow], evidence: tuple[str, ...]
) -> None:
    result = match_window([C1, replace(C1, event_id="c2")], rows)

    assert result.postable_captures == ()
    assert result.matches == ()
    assert result.waiting == ()
    assert reported(result) == [(ExceptionReason.DUPLICATE_CAPTURE, evidence)]


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        (GARBLED_REF, ExceptionReason.GARBLED_REFERENCE),
        (make_ref(2), ExceptionReason.MISSING_IN_LEDGER),
    ],
)
def test_each_row_without_a_payment_is_reported_alone(ref: str, reason: ExceptionReason) -> None:
    result = match_window([], [replace(R1, payment_ref=ref), replace(R2, payment_ref=ref)])

    assert reported(result) == [(reason, ("r1",)), (reason, ("r2",))]


LATE_1 = replace(R1, window_id="w2")
LATE_2 = replace(R2, window_id="w2")
C1_ID, LATE_1_ID, LATE_2_ID = Evidence("w1", "c1"), Evidence("w2", "r1"), Evidence("w2", "r2")


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param([LATE_1], MatchDecision(PaymentMatch(C1, LATE_1), ()), id="clean"),
        pytest.param(
            [LATE_2, LATE_1],
            MatchDecision(
                PaymentMatch(C1, LATE_1),
                (
                    ReconciliationException(
                        "w2", ExceptionReason.DUPLICATE_ROW, (LATE_1_ID, LATE_2_ID)
                    ),
                ),
            ),
            id="identical-rows",
        ),
        pytest.param(
            [LATE_1, replace(LATE_2, currency="EUR")],
            MatchDecision(
                None,
                (
                    ReconciliationException(
                        "w2", ExceptionReason.DUPLICATE_ROW, (C1_ID, LATE_1_ID, LATE_2_ID)
                    ),
                ),
            ),
            id="differing-rows",
        ),
        pytest.param(
            [replace(LATE_1, currency="EUR")],
            MatchDecision(
                None,
                (
                    ReconciliationException(
                        "w2", ExceptionReason.CURRENCY_MISMATCH, (C1_ID, LATE_1_ID)
                    ),
                ),
            ),
            id="currency",
        ),
        pytest.param(
            [replace(LATE_1, gross_minor=1100, net_minor=1070)],
            MatchDecision(
                None,
                (
                    ReconciliationException(
                        "w2", ExceptionReason.AMOUNT_MISMATCH, (C1_ID, LATE_1_ID)
                    ),
                ),
            ),
            id="amount",
        ),
        pytest.param(
            [replace(LATE_1, fee_minor=40, net_minor=960)],
            MatchDecision(
                None,
                (ReconciliationException("w2", ExceptionReason.FEE_MISMATCH, (C1_ID, LATE_1_ID)),),
            ),
            id="fee",
        ),
    ],
)
def test_exceptions_for_late_rows_belong_to_the_window_of_the_rows(
    rows: list[SettlementRow], expected: MatchDecision
) -> None:
    assert match_payment(C1, rows) == expected


@pytest.mark.parametrize(
    ("rows", "problem"),
    [
        pytest.param([], "no rows", id="no-rows"),
        pytest.param([R1, LATE_2], "one window", id="two-windows"),
        pytest.param([replace(R1, payment_ref=make_ref(2))], make_ref(2), id="another-reference"),
        pytest.param(
            [R1, replace(R2, payment_ref=make_ref(2))], make_ref(2), id="one-other-reference"
        ),
    ],
)
def test_a_payment_is_decided_only_by_its_own_rows_of_one_window(
    rows: list[SettlementRow], problem: str
) -> None:
    with pytest.raises(ValueError, match=problem):
        match_payment(C1, rows)


def test_a_second_payout_belongs_to_its_own_window_and_names_the_first() -> None:
    assert build_duplicate_row_exception(R1.evidence, LATE_1) == ReconciliationException(
        "w2", ExceptionReason.DUPLICATE_ROW, (Evidence("w1", "r1"), LATE_1_ID)
    )


def test_a_fact_whose_counterpart_is_missing_is_reported_alone_in_its_own_window() -> None:
    assert build_missing_in_settlement_exception(C1) == ReconciliationException(
        "w1", ExceptionReason.MISSING_IN_SETTLEMENT, (Evidence("w1", "c1"),)
    )
    assert build_missing_in_ledger_exception(R1) == ReconciliationException(
        "w1", ExceptionReason.MISSING_IN_LEDGER, (Evidence("w1", "r1"),)
    )


def test_facts_are_grouped_by_the_reference_they_name() -> None:
    unknown = replace(R3, payment_ref=GARBLED_REF)
    unpaid = replace(C1, event_id="c2", payment_ref=make_ref(2))

    assert group_facts_by_payment(iter([C1, unpaid]), iter([R1, unknown, R2])) == {
        REF: PaymentFacts([C1], [R1, R2]),
        make_ref(2): PaymentFacts([unpaid], []),
        GARBLED_REF: PaymentFacts([], [unknown]),
    }


def test_exception_id_is_stable_and_evidence_is_sorted() -> None:
    row, capture = Evidence("w1", "r1"), Evidence("w1", "c1")
    exception = ReconciliationException("w1", ExceptionReason.FEE_MISMATCH, (row, capture))
    encoded = json.dumps([["w1", "c1"], ["w1", "r1"]]).encode()
    digest = hashlib.sha256(encoded).hexdigest()[:16]

    assert exception.evidence == (capture, row)
    assert exception.exception_id == f"w1:fee_mismatch:{digest}"


def test_exception_ids_tell_windows_and_line_breaks_apart() -> None:
    def id_of(*evidence: Evidence) -> str:
        return ReconciliationException("w1", ExceptionReason.DUPLICATE_ROW, evidence).exception_id

    assert id_of(Evidence("w1", "a")) != id_of(Evidence("w2", "a"))
    assert id_of(Evidence("w", "a\nb")) != id_of(Evidence("w", "a"), Evidence("w", "b"))


def test_outputs_are_sorted() -> None:
    captures = [replace(C1, event_id=f"c{n}", payment_ref=make_ref(n)) for n in (5, 3, 1, 4, 2)]
    rows = [replace(R1, event_id=f"r{n}", payment_ref=make_ref(n)) for n in (2, 3, 1, 9, 8, 7)]

    result = match_window(captures, rows)

    assert [c.event_id for c in result.postable_captures] == ["c1", "c2", "c3", "c4", "c5"]
    assert [m.capture.event_id for m in result.matches] == ["c1", "c2", "c3"]
    assert [c.event_id for c in result.waiting] == ["c4", "c5"]
    ids = [e.exception_id for e in result.exceptions]
    assert len(ids) == 3
    assert ids == sorted(ids)


@pytest.mark.parametrize(
    ("captures", "rows"),
    [
        ([C1], [replace(R1, window_id="w2")]),
        ([C1, replace(C1, event_id="c2", window_id="w2")], []),
        ([], [R1, replace(R2, window_id="w2")]),
    ],
    ids=["capture-and-row", "captures", "rows"],
)
def test_inputs_from_two_windows_are_rejected(
    captures: list[PaymentCapturedEvent], rows: list[SettlementRow]
) -> None:
    with pytest.raises(ValueError, match="one window"):
        match_window(captures, rows)


def test_accepts_one_shot_iterables() -> None:
    assert match_window(iter([C1]), iter([R1])) == match_window([C1], [R1])


# Few reference numbers and amounts so that collisions happen. Rows drawn purely at random almost
# never match, so most rows are built from a capture, some with a wrong field, plus noise.
MAX_EVENTS = 12
numbers = st.integers(min_value=1, max_value=4)
row_refs = st.one_of(numbers.map(make_ref), st.just(GARBLED_REF))
amounts = st.sampled_from([1000, 1100])
noise_row = st.tuples(
    row_refs,
    amounts,
    st.sampled_from([30, 40]),
    st.sampled_from([960, 970]),
    st.sampled_from(["USD", "EUR"]),
)
noise_rows: st.SearchStrategy[list[tuple[str, int, int, int, str]]] = st.one_of(
    st.just([]),
    st.lists(noise_row, max_size=2),
    st.lists(noise_row, max_size=MAX_EVENTS),
)
# Draws from lists are mostly short, so the number of distinct references is drawn explicitly.
unique_numbers = st.sampled_from([0, 1, 2, 3, 4, 4, 4]).flatmap(
    lambda size: st.lists(numbers, min_size=size, max_size=size, unique=True)
)
repeated_numbers: st.SearchStrategy[list[int]] = st.one_of(
    st.just([]), st.just([]), st.lists(numbers, max_size=MAX_EVENTS - 4)
)


@st.composite
def windows(draw: st.DrawFn) -> tuple[list[PaymentCapturedEvent], list[SettlementRow]]:
    captures = [
        PaymentCapturedEvent(f"c{i}", "w1", make_ref(number), draw(amounts), "USD", 30)
        for i, number in enumerate(draw(unique_numbers) + draw(repeated_numbers))
    ]
    fields = []
    for c in captures:
        ref, gross, currency = c.payment_ref, c.amount_minor, c.currency
        clean = (ref, gross, 30, gross - 30, currency)
        wrong_fee = (ref, gross, 40, gross - 40, currency)
        wrong_net = (ref, gross, 30, gross - 40, currency)
        wrong_currency = (ref, gross, 30, gross - 30, "EUR")
        row = draw(st.sampled_from([clean] * 7 + [wrong_fee, wrong_net, wrong_currency]))
        # No row, one row, or the same row delivered again under a new event ID.
        fields += [row] * draw(st.sampled_from([0, 1, 1, 1, 2, 3]))
    fields += draw(noise_rows)
    rows = [SettlementRow(f"r{i}", "w1", *f) for i, f in enumerate(fields[:MAX_EVENTS])]
    return captures, rows


@given(windows(), st.randoms())
def test_order_never_matters(
    window: tuple[list[PaymentCapturedEvent], list[SettlementRow]], rng: random.Random
) -> None:
    captures, rows = window
    expected = match_window(captures, rows)
    rng.shuffle(captures)
    rng.shuffle(rows)

    assert match_window(captures, rows) == expected


@given(windows())
def test_every_row_is_accounted_for_and_no_payment_matches_twice(
    window: tuple[list[PaymentCapturedEvent], list[SettlementRow]],
) -> None:
    captures, rows = window
    result = match_window(captures, rows)

    matched = {m.row.event_id for m in result.matches}
    cited = {x.event_id for e in result.exceptions for x in e.evidence}
    assert {row.event_id for row in rows} <= matched | cited

    refs = [m.capture.payment_ref for m in result.matches]
    assert len(refs) == len(set(refs))
    assert all(m.capture in result.postable_captures for m in result.matches)


@given(windows())
def test_each_payment_is_matched_without_regard_to_the_others(
    window: tuple[list[PaymentCapturedEvent], list[SettlementRow]],
) -> None:
    captures, rows = window
    alone = [
        match_window(
            [capture for capture in captures if capture.payment_ref == ref],
            [row for row in rows if row.payment_ref == ref],
        )
        for ref in {c.payment_ref for c in captures} | {r.payment_ref for r in rows}
    ]

    # Sorted lists and not sets, so that an item reported for two references is noticed.
    postable = [capture for result in alone for capture in result.postable_captures]
    matches = [match for result in alone for match in result.matches]
    exceptions = [exception for result in alone for exception in result.exceptions]
    waiting = [capture for result in alone for capture in result.waiting]
    assert match_window(captures, rows) == WindowMatchResult(
        postable_captures=tuple(sorted(postable, key=lambda c: c.event_id)),
        matches=tuple(sorted(matches, key=lambda m: m.capture.event_id)),
        exceptions=tuple(sorted(exceptions, key=lambda e: e.exception_id)),
        waiting=tuple(sorted(waiting, key=lambda c: c.event_id)),
    )
