import hashlib
import json
import random
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.events import Evidence, PaymentCaptured, SettlementRow
from domain.matching import Match, MatchResult, ReasonCode, ReconException, match
from domain.refs import make_ref

Expected = list[tuple[ReasonCode, tuple[str, ...]]]

REF = make_ref(1)
GARBLED_REF = REF[:-2] + ("11" if REF.endswith("10") else "10")

C1 = PaymentCaptured("c1", "w1", REF, 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", REF, 1000, 30, 970, "USD")
R2 = replace(R1, event_id="r2")
R3 = replace(R1, event_id="r3")


def reported(result: MatchResult) -> Expected:
    """The event IDs alone, as each result here comes from one window."""
    return sorted((e.reason, tuple(x.event_id for x in e.evidence)) for e in result.exceptions)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [replace(R1, payment_ref=GARBLED_REF)],
            [
                (ReasonCode.GARBLED_REFERENCE, ("r1",)),
                (ReasonCode.MISSING_IN_SETTLEMENT, ("c1",)),
            ],
            id="garbled",
        ),
        pytest.param(
            [replace(R1, payment_ref=make_ref(2))],
            [
                (ReasonCode.MISSING_IN_LEDGER, ("r1",)),
                (ReasonCode.MISSING_IN_SETTLEMENT, ("c1",)),
            ],
            id="unknown",
        ),
        pytest.param([], [(ReasonCode.MISSING_IN_SETTLEMENT, ("c1",))], id="no-row"),
        pytest.param(
            [replace(R1, currency="EUR")],
            [(ReasonCode.CURRENCY_MISMATCH, ("c1", "r1"))],
            id="currency",
        ),
        pytest.param(
            [replace(R1, gross_minor=1100, net_minor=1070)],
            [(ReasonCode.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="gross",
        ),
        pytest.param(
            [replace(R1, net_minor=960)],
            [(ReasonCode.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="bad-net",
        ),
        pytest.param(
            [replace(R1, gross_minor=-1000, fee_minor=0, net_minor=-1000)],
            [(ReasonCode.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="refund-line",
        ),
        pytest.param(
            [replace(R1, fee_minor=40, net_minor=960)],
            [(ReasonCode.FEE_MISMATCH, ("c1", "r1"))],
            id="fee",
        ),
        pytest.param(
            [replace(R1, currency="EUR", gross_minor=1100)],
            [(ReasonCode.CURRENCY_MISMATCH, ("c1", "r1"))],
            id="currency-before-amount",
        ),
        pytest.param(
            [replace(R1, gross_minor=1100, fee_minor=40, net_minor=1060)],
            [(ReasonCode.AMOUNT_MISMATCH, ("c1", "r1"))],
            id="amount-before-fee",
        ),
        pytest.param(
            [R1, replace(R2, fee_minor=40, net_minor=960)],
            [(ReasonCode.DUPLICATE_ROW, ("c1", "r1", "r2"))],
            id="differing-rows",
        ),
        pytest.param(
            [R1, R2, replace(R3, currency="EUR")],
            [(ReasonCode.DUPLICATE_ROW, ("c1", "r1", "r2", "r3"))],
            id="one-differing-row-taints-group",
        ),
    ],
)
def test_unsettleable_capture_still_posts(rows: list[SettlementRow], expected: Expected) -> None:
    result = match([C1], rows)

    assert reported(result) == expected
    assert result.matches == ()
    assert result.postable_captures == (C1,)


def test_clean_pair_matches() -> None:
    assert match([C1], [R1]) == MatchResult((C1,), (Match(C1, R1),), ())


def test_identical_rows_keep_the_lowest_event_id() -> None:
    result = match([C1], [R3, R2, R1])

    assert result.matches == (Match(C1, R1),)
    assert result.postable_captures == (C1,)
    assert reported(result) == [
        (ReasonCode.DUPLICATE_ROW, ("r1", "r2")),
        (ReasonCode.DUPLICATE_ROW, ("r1", "r3")),
    ]


def test_kept_row_of_identical_rows_is_still_checked() -> None:
    result = match([C1], [replace(R1, currency="EUR"), replace(R2, currency="EUR")])

    assert result.matches == ()
    assert result.postable_captures == (C1,)
    assert reported(result) == [
        (ReasonCode.CURRENCY_MISMATCH, ("c1", "r1")),
        (ReasonCode.DUPLICATE_ROW, ("r1", "r2")),
    ]


@pytest.mark.parametrize(
    ("rows", "evidence"),
    [([R1, R2], ("c1", "c2", "r1", "r2")), ([], ("c1", "c2"))],
    ids=["with-rows", "without-rows"],
)
def test_duplicate_captures_never_post(
    rows: list[SettlementRow], evidence: tuple[str, ...]
) -> None:
    result = match([C1, replace(C1, event_id="c2")], rows)

    assert result.postable_captures == ()
    assert result.matches == ()
    assert reported(result) == [(ReasonCode.DUPLICATE_CAPTURE, evidence)]


@pytest.mark.parametrize(
    ("ref", "reason"),
    [(GARBLED_REF, ReasonCode.GARBLED_REFERENCE), (make_ref(2), ReasonCode.MISSING_IN_LEDGER)],
)
def test_each_row_without_a_payment_is_reported_alone(ref: str, reason: ReasonCode) -> None:
    result = match([], [replace(R1, payment_ref=ref), replace(R2, payment_ref=ref)])

    assert reported(result) == [(reason, ("r1",)), (reason, ("r2",))]


def test_exception_id_is_stable_and_evidence_is_sorted() -> None:
    row, capture = Evidence("w1", "r1"), Evidence("w1", "c1")
    exception = ReconException("w1", ReasonCode.FEE_MISMATCH, (row, capture))
    encoded = json.dumps([["w1", "c1"], ["w1", "r1"]]).encode()
    digest = hashlib.sha256(encoded).hexdigest()[:16]

    assert exception.evidence == (capture, row)
    assert exception.exception_id == f"w1:fee_mismatch:{digest}"


def test_exception_ids_tell_windows_and_line_breaks_apart() -> None:
    def id_of(*evidence: Evidence) -> str:
        return ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence).exception_id

    assert id_of(Evidence("w1", "a")) != id_of(Evidence("w2", "a"))
    assert id_of(Evidence("w", "a\nb")) != id_of(Evidence("w", "a"), Evidence("w", "b"))


def test_outputs_are_sorted() -> None:
    captures = [replace(C1, event_id=f"c{n}", payment_ref=make_ref(n)) for n in (3, 1, 2)]
    rows = [replace(R1, event_id=f"r{n}", payment_ref=make_ref(n)) for n in (2, 3, 1, 9, 8, 7)]

    result = match(captures, rows)

    assert [c.event_id for c in result.postable_captures] == ["c1", "c2", "c3"]
    assert [m.capture.event_id for m in result.matches] == ["c1", "c2", "c3"]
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
    captures: list[PaymentCaptured], rows: list[SettlementRow]
) -> None:
    with pytest.raises(ValueError, match="one window"):
        match(captures, rows)


def test_accepts_one_shot_iterables() -> None:
    assert match(iter([C1]), iter([R1])) == match([C1], [R1])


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
def windows(draw: st.DrawFn) -> tuple[list[PaymentCaptured], list[SettlementRow]]:
    captures = [
        PaymentCaptured(f"c{i}", "w1", make_ref(number), draw(amounts), "USD", 30)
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
    window: tuple[list[PaymentCaptured], list[SettlementRow]], rng: random.Random
) -> None:
    captures, rows = window
    expected = match(captures, rows)
    rng.shuffle(captures)
    rng.shuffle(rows)

    assert match(captures, rows) == expected


@given(windows())
def test_every_row_is_accounted_for_and_no_payment_matches_twice(
    window: tuple[list[PaymentCaptured], list[SettlementRow]],
) -> None:
    captures, rows = window
    result = match(captures, rows)

    matched = {m.row.event_id for m in result.matches}
    cited = {x.event_id for e in result.exceptions for x in e.evidence}
    assert {row.event_id for row in rows} <= matched | cited

    refs = [m.capture.payment_ref for m in result.matches]
    assert len(refs) == len(set(refs))
    assert all(m.capture in result.postable_captures for m in result.matches)
