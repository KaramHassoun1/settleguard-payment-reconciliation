"""Splitting a window by payment reference."""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.events import (
    MAX_ID_BYTES,
    Event,
    PaymentCapturedEvent,
    SettlementRow,
    WindowClosedEvent,
)
from domain.models.payment_match import match_window
from domain.models.window_part import (
    BUCKETS,
    WindowPart,
    calculate_bucket,
    has_all_parts,
    split_window,
)
from tests.fakes import WINDOW_DATE
from tests.strategies import deliveries


def test_the_hash_of_a_reference_never_changes() -> None:
    assert calculate_bucket("PAY-0000000001-95") == 45132
    assert calculate_bucket("PAY-0000000002-92") == 22422
    assert calculate_bucket("") == 58288


@pytest.mark.parametrize("count", [1, 2, 3, 7, 40, BUCKETS])
def test_every_bucket_belongs_to_exactly_one_part(count: int) -> None:
    ranges = [WindowPart("w1", index, count).buckets for index in range(count)]
    covered = [bucket for first, last in ranges for bucket in range(first, last + 1)]
    assert covered == list(range(BUCKETS))


def test_a_part_holds_the_references_whose_bucket_is_in_its_range() -> None:
    # Bucket 45132 is in the third of four equal ranges.
    ref = "PAY-0000000001-95"
    assert [WindowPart("w1", index, 4).holds(ref) for index in range(4)] == [
        False,
        False,
        True,
        False,
    ]
    # Alone in a range, so that the bucket is both its first and its last.
    assert WindowPart("w1", 45132, BUCKETS).holds(ref)
    assert not WindowPart("w1", 45131, BUCKETS).holds(ref)
    assert not WindowPart("w1", 45133, BUCKETS).holds(ref)


@pytest.mark.parametrize(
    ("facts", "parts"), [(0, 1), (1, 1), (10_000, 1), (10_001, 2), (397_966, 40)]
)
def test_a_window_is_split_by_its_expected_facts(facts: int, parts: int) -> None:
    captures = facts // 3
    close = WindowClosedEvent("close", "w1", captures, facts - captures, WINDOW_DATE)
    assert split_window(close) == [WindowPart("w1", index, parts) for index in range(parts)]


def test_a_window_has_no_more_parts_than_buckets() -> None:
    parts = split_window(
        WindowClosedEvent("close", "w1", BUCKETS, 1, WINDOW_DATE), facts_per_part=1
    )
    assert len(parts) == BUCKETS


@pytest.mark.parametrize("facts_per_part", [0, -1])
def test_a_window_cannot_be_split_into_parts_of_no_facts(facts_per_part: int) -> None:
    with pytest.raises(ValueError, match="facts_per_part"):
        split_window(WindowClosedEvent("close", "w1", 1, 1, WINDOW_DATE), facts_per_part)


@pytest.mark.parametrize(("index", "count"), [(-1, 1), (1, 1), (0, 0), (0, -1), (0, BUCKETS + 1)])
def test_a_part_that_cannot_exist_is_refused(index: int, count: int) -> None:
    with pytest.raises(ValueError):
        WindowPart("w1", index, count)


@pytest.mark.parametrize(
    ("index", "count"), [(False, 1), (0, True), (0.0, 1), (0, 1.0), ("0", 1), (None, 1)]
)
def test_a_number_of_another_type_is_refused(index: Any, count: Any) -> None:
    with pytest.raises(TypeError):
        WindowPart("w1", index, count)


@pytest.mark.parametrize(
    ("window_id", "error"),
    [
        (None, TypeError),
        (1, TypeError),
        ("", ValueError),
        ("\ud800", ValueError),
        ("x" * (MAX_ID_BYTES + 1), ValueError),
        # Short enough in characters, but not in bytes.
        ("é" * (MAX_ID_BYTES // 2 + 1), ValueError),
    ],
)
def test_a_part_needs_a_window_id_that_an_event_can_have(
    window_id: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        WindowPart(window_id, 0, 1)


def test_the_longest_window_id_is_accepted() -> None:
    assert WindowPart("é" * (MAX_ID_BYTES // 2), 0, 1).window_id == "é" * (MAX_ID_BYTES // 2)


@pytest.mark.parametrize(
    ("posted", "whole"),
    [
        pytest.param([], False, id="nothing"),
        pytest.param([(0, 1)], True, id="in one go"),
        pytest.param([(0, 2)], False, id="half"),
        pytest.param([(0, 2), (0, 2)], False, id="the same half twice"),
        pytest.param([(0, 2), (1, 3)], False, id="parts of two splits"),
        # Every number from 0 to 2 is there, but no split has all of its own.
        pytest.param([(0, 2), (1, 3), (2, 3)], False, id="most of two splits"),
        pytest.param([(0, 2), (1, 2), (0, 3)], True, id="one of two splits"),
    ],
)
def test_a_window_is_posted_whole_once_one_split_is_complete(
    posted: list[tuple[int, int]], whole: bool
) -> None:
    assert has_all_parts([WindowPart("w1", index, count) for index, count in posted]) is whole


def test_every_part_of_a_split_is_needed() -> None:
    parts = split_window(WindowClosedEvent("close", "w1", 40, 0, WINDOW_DATE), facts_per_part=1)
    assert has_all_parts(parts)
    for missing in parts:
        assert not has_all_parts([part for part in parts if part != missing])


@pytest.mark.parametrize(
    "parts",
    [
        # Two whole ones, two halves that only look like a whole, and two parts that do not.
        [WindowPart("w1", 0, 1), WindowPart("w2", 0, 1)],
        [WindowPart("w1", 0, 2), WindowPart("w2", 1, 2)],
        [WindowPart("w1", 0, 3), WindowPart("w2", 1, 3)],
    ],
)
def test_parts_of_two_windows_are_refused(parts: list[WindowPart]) -> None:
    with pytest.raises(ValueError, match="more than one window: w1, w2"):
        has_all_parts(parts)


@given(deliveries(), st.integers(1, 50))
def test_matching_the_parts_equals_matching_the_window(
    deliveries: tuple[list[Event], list[Event]], count: int
) -> None:
    events, _ = deliveries
    captures = [event for event in events if isinstance(event, PaymentCapturedEvent)]
    rows = [event for event in events if isinstance(event, SettlementRow)]
    whole = match_window(captures, rows)

    results = [
        match_window(
            [capture for capture in captures if part.holds(capture.payment_ref)],
            [row for row in rows if part.holds(row.payment_ref)],
        )
        for part in (WindowPart("w1", index, count) for index in range(count))
    ]

    # Sorted lists and not sets, so that an item found by two parts is noticed.
    postable = [capture for result in results for capture in result.postable_captures]
    assert sorted(postable, key=lambda c: c.event_id) == list(whole.postable_captures)
    matches = [match for result in results for match in result.matches]
    assert sorted(matches, key=lambda m: m.capture.event_id) == list(whole.matches)
    exceptions = [exception for result in results for exception in result.exceptions]
    assert sorted(exceptions, key=lambda e: e.exception_id) == list(whole.exceptions)
    waiting = [capture for result in results for capture in result.waiting]
    assert sorted(waiting, key=lambda c: c.event_id) == list(whole.waiting)
