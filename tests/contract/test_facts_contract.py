"""What every fact store must do, in all of its roles."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from domain.models.errors import FactConflict
from domain.models.events import Evidence, PaymentCaptured, SettlementRow, WindowClosed
from domain.models.facts import AddResult, Fact
from domain.models.parts import BUCKETS, Part, bucket_of
from domain.models.refs import make_ref
from tests.assembly import AnyFactStore
from tests.fakes import WINDOW_DATE

CAPTURE = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosed("close", "w1", 1, 1, WINDOW_DATE)


@pytest.mark.parametrize("fact", [CAPTURE, ROW])
def test_a_fact_is_added_once(facts: AnyFactStore, fact: Fact) -> None:
    assert facts.add(fact) is AddResult.ADDED
    assert facts.add(fact) is AddResult.EXISTS
    assert sum(facts.counts("w1")) == 1


def test_eight_racing_adds_store_once(facts: AnyFactStore) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(facts.add, [CAPTURE] * 8))
    assert results.count(AddResult.ADDED) == 1
    assert results.count(AddResult.EXISTS) == 7
    assert facts.counts("w1") == (1, 0)


def test_a_closed_window_stores_no_new_fact(facts: AnyFactStore) -> None:
    facts.add(CAPTURE)
    facts.add(ROW)
    facts.mark_closed(CLOSE)
    # Enough facts to meet many different gates of a store that has them.
    late = [replace(CAPTURE, event_id=f"late{n}") for n in range(100)]
    assert {facts.add(fact) for fact in late} == {AddResult.WINDOW_CLOSED}
    assert facts.counts("w1") == (1, 1)
    assert facts.load("w1") == ([CAPTURE], [ROW])
    assert facts.add(replace(CAPTURE, window_id="w2")) is AddResult.ADDED


def test_closing_freezes_a_window_that_is_still_receiving(facts: AnyFactStore) -> None:
    arriving = [replace(CAPTURE, event_id=f"c{n}") for n in range(400)]
    with ThreadPoolExecutor(8) as pool:
        results = pool.map(facts.add, arriving)
        deadline = time.monotonic() + 10
        while facts.counts("w1")[0] < 50:
            assert time.monotonic() < deadline, "the facts are not being stored"
        facts.mark_closed(CLOSE)
        frozen, _ = facts.load("w1")
        added = {
            fact
            for fact, result in zip(arriving, results, strict=True)
            if result is AddResult.ADDED
        }
    assert set(frozen) == added
    assert set(facts.load("w1")[0]) == added


@pytest.mark.parametrize("fact", [CAPTURE, ROW])
def test_a_stored_fact_exists_even_after_close(facts: AnyFactStore, fact: Fact) -> None:
    facts.add(fact)
    facts.mark_closed(CLOSE)
    assert facts.add(fact) is AddResult.EXISTS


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
    facts.add(stored)
    if closed:
        facts.mark_closed(CLOSE)
    before = facts.load("w1")
    with pytest.raises(FactConflict):
        facts.add(other)
    assert facts.load("w1") == before


def test_facts_are_read_back_for_their_own_window_only(facts: AnyFactStore) -> None:
    captures = [replace(CAPTURE, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(40)]
    # Rows keep whatever the provider claims.
    rows = [replace(ROW, event_id=f"r{n}", net_minor=-n, payment_ref="") for n in range(30)]
    elsewhere = replace(CAPTURE, window_id="w2", amount_minor=5000)
    everything: list[Fact] = [*captures, *rows, elsewhere]
    assert {facts.add(fact) for fact in everything} == {AddResult.ADDED}

    assert facts.counts("w1") == (40, 30)
    loaded_captures, loaded_rows = facts.load("w1")
    assert len(loaded_captures) == 40
    assert set(loaded_captures) == set(captures)
    assert len(loaded_rows) == 30
    assert set(loaded_rows) == set(rows)
    assert facts.counts("w2") == (1, 0)
    assert facts.load("w2") == ([elsewhere], [])
    assert facts.counts("w3") == (0, 0)
    assert facts.load("w3") == ([], [])


def test_hundreds_of_facts_are_found_by_their_evidence(facts: AnyFactStore) -> None:
    # Each ID is in both windows, for a capture in one and for a row in the other.
    captures = [replace(CAPTURE, event_id=f"e{n}", payment_ref=make_ref(n)) for n in range(125)]
    rows = [replace(ROW, event_id=f"e{n}", window_id="w2", net_minor=-n) for n in range(125)]
    everything: list[Fact] = [*captures, *rows]
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(facts.add, [*everything, CAPTURE])) == {AddResult.ADDED}

    # An ID that only another window has, and a window that holds nothing.
    unknown = [Evidence("w2", "c1"), Evidence("w3", "e1")]
    asked = [*(fact.evidence for fact in everything), *unknown]

    assert facts.facts_of(asked) == {fact.evidence: fact for fact in everything}


def test_evidence_can_be_repeated_unknown_or_empty(facts: AnyFactStore) -> None:
    facts.add(CAPTURE)
    assert facts.facts_of([CAPTURE.evidence] * 3) == {CAPTURE.evidence: CAPTURE}
    assert facts.facts_of({ROW.evidence}) == {}
    assert facts.facts_of([]) == {}


def test_a_window_is_closed_once(facts: AnyFactStore) -> None:
    assert facts.closed_window("w1") is None
    facts.mark_closed(CLOSE)
    facts.mark_closed(CLOSE)
    facts.mark_closed(replace(CLOSE, event_id="again"))
    assert facts.closed_window("w1") == CLOSE
    assert facts.closed_window("w2") is None
    assert facts.counts("w1") == (0, 0)


@pytest.mark.parametrize(
    "other",
    [
        replace(CLOSE, expected_captures=2),
        replace(CLOSE, expected_rows=2),
        replace(CLOSE, window_date=date(2027, 1, 2)),
    ],
)
def test_closing_with_other_counts_or_another_date_is_a_conflict(
    facts: AnyFactStore, other: WindowClosed
) -> None:
    facts.mark_closed(CLOSE)
    with pytest.raises(FactConflict, match="other counts or another date"):
        facts.mark_closed(other)
    assert facts.closed_window("w1") == CLOSE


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
        assert set(pool.map(facts.add, everything)) == {AddResult.ADDED}

    for count in (1, 5):
        parts = [Part("w1", index, count) for index in range(count)]
        loaded = [facts.load_part(part) for part in parts]
        for part, (part_captures, part_rows) in zip(parts, loaded, strict=True):
            assert part_captures
            assert part_rows
            refs = [c.payment_ref for c in part_captures] + [r.payment_ref for r in part_rows]
            assert all(map(part.holds, refs))
        loaded_captures = [capture for part_captures, _ in loaded for capture in part_captures]
        loaded_rows = [row for _, part_rows in loaded for row in part_rows]
        assert (len(loaded_captures), set(loaded_captures)) == (80, set(captures))
        assert (len(loaded_rows), set(loaded_rows)) == (120, set(rows))
    assert facts.load_part(Part("w2", 0, 1)) == ([elsewhere], [])
    assert facts.load_part(Part("w3", 0, 1)) == ([], [])


def test_a_part_includes_its_first_and_its_last_bucket(facts: AnyFactStore) -> None:
    facts.add(CAPTURE)
    facts.add(ROW)
    # With as many parts as buckets, a part is one bucket, which is both its first and its last.
    bucket = bucket_of(CAPTURE.payment_ref)
    assert facts.load_part(Part("w1", bucket, BUCKETS)) == ([CAPTURE], [ROW])
    for neighbour in (bucket - 1, bucket + 1):
        assert facts.load_part(Part("w1", neighbour, BUCKETS)) == ([], [])


def test_posted_parts_are_remembered_per_window(facts: AnyFactStore) -> None:
    assert facts.posted_parts("w1") == set()
    first, last = Part("w1", 0, 2), Part("w1", BUCKETS - 1, BUCKETS)
    facts.mark_posted(first)
    facts.mark_posted(first)
    assert facts.posted_parts("w1") == {first}
    # The same number of another split is another part.
    facts.mark_posted(Part("w1", 0, 3))
    facts.mark_posted(last)
    facts.mark_posted(Part("w2", 1, 2))
    assert facts.posted_parts("w1") == {first, Part("w1", 0, 3), last}
    assert facts.posted_parts("w2") == {Part("w2", 1, 2)}
    assert facts.posted_parts("w3") == set()


def test_recording_a_part_changes_neither_facts_nor_the_closed_window(facts: AnyFactStore) -> None:
    facts.add(CAPTURE)
    facts.add(ROW)
    facts.mark_posted(Part("w1", 0, 2))
    # The window is still open, as far as facts are concerned.
    assert facts.closed_window("w1") is None
    late = replace(ROW, event_id="r2")
    assert facts.add(late) is AddResult.ADDED

    close = replace(CLOSE, expected_rows=2)
    facts.mark_closed(close)
    facts.mark_posted(Part("w1", 1, 2))
    assert facts.closed_window("w1") == close
    assert facts.counts("w1") == (1, 2)
    captures, rows = facts.load("w1")
    assert (captures, set(rows)) == ([CAPTURE], {ROW, late})
    assert facts.posted_parts("w1") == {Part("w1", 0, 2), Part("w1", 1, 2)}
