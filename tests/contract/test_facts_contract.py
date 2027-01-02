"""What every fact store must do, in all of its roles."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from domain.models.errors import FactConflictError
from domain.models.events import Evidence, PaymentCapturedEvent, SettlementRow, WindowClosedEvent
from domain.models.fact import Fact, FactAddResult
from domain.models.payment_ref import make_ref
from domain.models.window_part import BUCKETS, WindowPart, calculate_bucket
from tests.assembly import AnyFactStore
from tests.fakes import WINDOW_DATE

CAPTURE = PaymentCapturedEvent("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosedEvent("close", "w1", 1, 1, WINDOW_DATE)


@pytest.mark.parametrize("fact", [CAPTURE, ROW])
def test_a_fact_is_added_once(facts: AnyFactStore, fact: Fact) -> None:
    assert facts.add_fact(fact) is FactAddResult.ADDED
    assert facts.add_fact(fact) is FactAddResult.EXISTS
    assert sum(facts.get_fact_counts("w1")) == 1


def test_eight_racing_adds_store_once(facts: AnyFactStore) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(facts.add_fact, [CAPTURE] * 8))
    assert results.count(FactAddResult.ADDED) == 1
    assert results.count(FactAddResult.EXISTS) == 7
    assert facts.get_fact_counts("w1") == (1, 0)


def test_a_closed_window_stores_no_new_fact(facts: AnyFactStore) -> None:
    facts.add_fact(CAPTURE)
    facts.add_fact(ROW)
    facts.mark_window_closed(CLOSE)
    # Enough facts to meet many different gates of a store that has them.
    late = [replace(CAPTURE, event_id=f"late{n}") for n in range(100)]
    assert {facts.add_fact(fact) for fact in late} == {FactAddResult.WINDOW_CLOSED}
    assert facts.get_fact_counts("w1") == (1, 1)
    assert facts.list_facts_for_window("w1") == ([CAPTURE], [ROW])
    assert facts.add_fact(replace(CAPTURE, window_id="w2")) is FactAddResult.ADDED


def test_closing_freezes_a_window_that_is_still_receiving(facts: AnyFactStore) -> None:
    arriving = [replace(CAPTURE, event_id=f"c{n}") for n in range(400)]
    with ThreadPoolExecutor(8) as pool:
        results = pool.map(facts.add_fact, arriving)
        deadline = time.monotonic() + 10
        while facts.get_fact_counts("w1")[0] < 50:
            assert time.monotonic() < deadline, "the facts are not being stored"
        facts.mark_window_closed(CLOSE)
        frozen, _ = facts.list_facts_for_window("w1")
        added = {
            fact
            for fact, result in zip(arriving, results, strict=True)
            if result is FactAddResult.ADDED
        }
    assert set(frozen) == added
    assert set(facts.list_facts_for_window("w1")[0]) == added


@pytest.mark.parametrize("fact", [CAPTURE, ROW])
def test_a_stored_fact_exists_even_after_close(facts: AnyFactStore, fact: Fact) -> None:
    facts.add_fact(fact)
    facts.mark_window_closed(CLOSE)
    assert facts.add_fact(fact) is FactAddResult.EXISTS


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize(
    ("stored", "other"),
    [
        pytest.param(CAPTURE, replace(CAPTURE, amount_minor=1001), id="capture"),
        pytest.param(ROW, replace(ROW, payment_ref="garbled"), id="row"),
        pytest.param(CAPTURE, replace(ROW, event_id="c1"), id="row with a capture's ID"),
        pytest.param(ROW, replace(CAPTURE, event_id="r1"), id="capture with a row's ID"),
    ],
)
def test_same_id_with_other_content_is_a_conflict(
    facts: AnyFactStore, stored: Fact, other: Fact, closed: bool
) -> None:
    facts.add_fact(stored)
    if closed:
        facts.mark_window_closed(CLOSE)
    before = facts.list_facts_for_window("w1")
    with pytest.raises(FactConflictError):
        facts.add_fact(other)
    assert facts.list_facts_for_window("w1") == before


def test_facts_are_read_back_for_their_own_window_only(facts: AnyFactStore) -> None:
    captures = [replace(CAPTURE, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(40)]
    # Rows keep whatever the provider claims.
    rows = [replace(ROW, event_id=f"r{n}", net_minor=-n, payment_ref="") for n in range(30)]
    elsewhere = replace(CAPTURE, window_id="w2", amount_minor=5000)
    everything: list[Fact] = [*captures, *rows, elsewhere]
    assert {facts.add_fact(fact) for fact in everything} == {FactAddResult.ADDED}

    assert facts.get_fact_counts("w1") == (40, 30)
    loaded_captures, loaded_rows = facts.list_facts_for_window("w1")
    assert len(loaded_captures) == 40
    assert set(loaded_captures) == set(captures)
    assert len(loaded_rows) == 30
    assert set(loaded_rows) == set(rows)
    assert facts.get_fact_counts("w2") == (1, 0)
    assert facts.list_facts_for_window("w2") == ([elsewhere], [])
    assert facts.get_fact_counts("w3") == (0, 0)
    assert facts.list_facts_for_window("w3") == ([], [])


def test_hundreds_of_facts_are_found_by_their_evidence(facts: AnyFactStore) -> None:
    # Each ID is in both windows, for a capture in one and for a row in the other.
    captures = [replace(CAPTURE, event_id=f"e{n}", payment_ref=make_ref(n)) for n in range(125)]
    rows = [replace(ROW, event_id=f"e{n}", window_id="w2", net_minor=-n) for n in range(125)]
    everything: list[Fact] = [*captures, *rows]
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(facts.add_fact, [*everything, CAPTURE])) == {FactAddResult.ADDED}

    # An ID that only another window has, and a window that holds nothing.
    unknown = [Evidence("w2", "c1"), Evidence("w3", "e1")]
    asked = [*(fact.evidence for fact in everything), *unknown]

    assert facts.list_facts_by_evidence(asked) == {fact.evidence: fact for fact in everything}


def test_evidence_can_be_repeated_unknown_or_empty(facts: AnyFactStore) -> None:
    facts.add_fact(CAPTURE)
    assert facts.list_facts_by_evidence([CAPTURE.evidence] * 3) == {CAPTURE.evidence: CAPTURE}
    assert facts.list_facts_by_evidence({ROW.evidence}) == {}
    assert facts.list_facts_by_evidence([]) == {}


def test_a_window_is_closed_once(facts: AnyFactStore) -> None:
    assert facts.find_window_closed_event("w1") is None
    facts.mark_window_closed(CLOSE)
    facts.mark_window_closed(CLOSE)
    facts.mark_window_closed(replace(CLOSE, event_id="again"))
    assert facts.find_window_closed_event("w1") == CLOSE
    assert facts.find_window_closed_event("w2") is None
    assert facts.get_fact_counts("w1") == (0, 0)


@pytest.mark.parametrize(
    "other",
    [
        replace(CLOSE, expected_captures=2),
        replace(CLOSE, expected_rows=2),
        replace(CLOSE, window_date=date(2027, 1, 2)),
    ],
)
def test_closing_with_other_counts_or_another_date_is_a_conflict(
    facts: AnyFactStore, other: WindowClosedEvent
) -> None:
    facts.mark_window_closed(CLOSE)
    with pytest.raises(FactConflictError, match="other counts or another date"):
        facts.mark_window_closed(other)
    assert facts.find_window_closed_event("w1") == CLOSE


def test_the_parts_of_a_window_hold_every_fact_once(facts: AnyFactStore) -> None:
    captures = [replace(CAPTURE, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(80)]
    claims = [make_ref(1), "", "Zahlung-ü", "支払い-1", "PAY-garbled"]
    rows = [
        replace(ROW, event_id=f"r{n}", payment_ref=claims[n % 5] if n < 40 else make_ref(n))
        for n in range(120)
    ]
    elsewhere = replace(CAPTURE, window_id="w2")
    everything: list[Fact] = [*captures, *rows, elsewhere]
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(facts.add_fact, everything)) == {FactAddResult.ADDED}

    for count in (1, 5):
        parts = [WindowPart("w1", index, count) for index in range(count)]
        loaded = [facts.list_facts_for_part(part) for part in parts]
        for part, (part_captures, part_rows) in zip(parts, loaded, strict=True):
            assert part_captures
            assert part_rows
            refs = [c.payment_ref for c in part_captures] + [r.payment_ref for r in part_rows]
            assert all(map(part.holds, refs))
        loaded_captures = [capture for part_captures, _ in loaded for capture in part_captures]
        loaded_rows = [row for _, part_rows in loaded for row in part_rows]
        assert (len(loaded_captures), set(loaded_captures)) == (80, set(captures))
        assert (len(loaded_rows), set(loaded_rows)) == (120, set(rows))
    assert facts.list_facts_for_part(WindowPart("w2", 0, 1)) == ([elsewhere], [])
    assert facts.list_facts_for_part(WindowPart("w3", 0, 1)) == ([], [])


def test_a_part_includes_its_first_and_its_last_bucket(facts: AnyFactStore) -> None:
    facts.add_fact(CAPTURE)
    facts.add_fact(ROW)
    # With as many parts as buckets, a part is one bucket, which is both its first and its last.
    bucket = calculate_bucket(CAPTURE.payment_ref)
    assert facts.list_facts_for_part(WindowPart("w1", bucket, BUCKETS)) == ([CAPTURE], [ROW])
    for neighbour in (bucket - 1, bucket + 1):
        assert facts.list_facts_for_part(WindowPart("w1", neighbour, BUCKETS)) == ([], [])


def test_posted_parts_are_remembered_per_window(facts: AnyFactStore) -> None:
    assert facts.list_posted_parts("w1") == set()
    first, last = WindowPart("w1", 0, 2), WindowPart("w1", BUCKETS - 1, BUCKETS)
    facts.mark_part_posted(first)
    facts.mark_part_posted(first)
    assert facts.list_posted_parts("w1") == {first}
    # The same number of another split is another part.
    facts.mark_part_posted(WindowPart("w1", 0, 3))
    facts.mark_part_posted(last)
    facts.mark_part_posted(WindowPart("w2", 1, 2))
    assert facts.list_posted_parts("w1") == {first, WindowPart("w1", 0, 3), last}
    assert facts.list_posted_parts("w2") == {WindowPart("w2", 1, 2)}
    assert facts.list_posted_parts("w3") == set()


def test_recording_a_part_changes_neither_facts_nor_the_closed_window(facts: AnyFactStore) -> None:
    facts.add_fact(CAPTURE)
    facts.add_fact(ROW)
    facts.mark_part_posted(WindowPart("w1", 0, 2))
    # The window is still open, as far as facts are concerned.
    assert facts.find_window_closed_event("w1") is None
    late = replace(ROW, event_id="r2")
    assert facts.add_fact(late) is FactAddResult.ADDED

    close = replace(CLOSE, expected_rows=2)
    facts.mark_window_closed(close)
    facts.mark_part_posted(WindowPart("w1", 1, 2))
    assert facts.find_window_closed_event("w1") == close
    assert facts.get_fact_counts("w1") == (1, 2)
    captures, rows = facts.list_facts_for_window("w1")
    assert (captures, set(rows)) == ([CAPTURE], {ROW, late})
    assert facts.list_posted_parts("w1") == {WindowPart("w1", 0, 2), WindowPart("w1", 1, 2)}
