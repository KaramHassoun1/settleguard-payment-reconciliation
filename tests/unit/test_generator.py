import os
import subprocess
import sys
from datetime import date

import pytest

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.payment_match import ExceptionReason, match_window
from domain.models.payment_ref import is_valid_ref, make_ref
from synthetic.generator import Dataset, generate


def facts(data: Dataset) -> list[PaymentCapturedEvent | SettlementRow]:
    return [*data.captures, *data.rows]


def refs(data: Dataset) -> set[str]:
    return {fact.payment_ref for fact in facts(data)}


def test_same_seed_same_data() -> None:
    assert generate(7, 500) == generate(7, 500)
    assert generate(7, 500) != generate(8, 500)


def test_same_seed_same_data_in_another_process() -> None:
    # String hashing differs between processes, so iterating a set would show up here.
    script = "from synthetic.generator import generate; print(repr(generate(7, 500).rows))"
    outputs = {
        subprocess.check_output(
            [sys.executable, "-c", script], env={**os.environ, "PYTHONHASHSEED": hash_seed}
        )
        for hash_seed in ("1", "2", "3", "4")
    }

    assert len(outputs) == 1


@pytest.mark.parametrize("seed", range(20))
def test_matcher_agrees_with_answer_key(seed: int) -> None:
    data = generate(seed, 500)
    assert len(data.rows) == 500

    result = match_window(data.captures, data.rows)

    assert frozenset(result.exceptions) == data.answer_key
    assert frozenset(result.waiting) == data.waiting
    # A payment without a row is an exception only days later, never within its window.
    assert {e.reason for e in data.answer_key} == set(ExceptionReason) - {
        ExceptionReason.DUPLICATE_CAPTURE,
        ExceptionReason.MISSING_IN_SETTLEMENT,
    }


def test_the_payments_behind_garbled_rows_wait_like_those_without_a_row() -> None:
    data = generate(1, 500)
    garbled = [e for e in data.answer_key if e.reason is ExceptionReason.GARBLED_REFERENCE]

    assert 0 < len(garbled) < len(data.waiting)
    assert data.waiting <= set(data.captures)
    assert not {c.payment_ref for c in data.waiting} & {row.payment_ref for row in data.rows}


@pytest.mark.parametrize("seed", range(200))
def test_smallest_window_has_exactly_the_rows_asked_for(seed: int) -> None:
    data = generate(seed, 20)

    result = match_window(data.captures, data.rows)
    assert len(data.rows) == 20
    assert frozenset(result.exceptions) == data.answer_key
    assert frozenset(result.waiting) == data.waiting


def test_fewer_than_20_rows_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least 20"):
        generate(1, 19)


def test_close_event_counts_the_captures_and_rows() -> None:
    data = generate(1, 100, "w7")

    assert data.close.window_id == "w7"
    assert data.close.expected_captures == len(data.captures)
    assert data.close.expected_rows == len(data.rows)
    assert data.events() == [*data.captures, *data.rows, data.close]
    assert {capture.window_id for capture in data.captures} == {"w7"}
    assert {row.window_id for row in data.rows} == {"w7"}


def test_the_close_event_has_the_date_of_the_window() -> None:
    assert generate(1, 100).close.window_date == date(2027, 1, 1)
    assert generate(1, 100, window_date=date(2027, 3, 4)).close.window_date == date(2027, 3, 4)


def test_event_ids_are_unique_and_opaque() -> None:
    data = generate(1, 500)
    ids = [fact.event_id for fact in facts(data)]

    assert len(set(ids)) == len(ids)
    assert data.close.event_id not in ids
    # A random token, so an ID says nothing about the scenario behind the event.
    assert all(len(i) == len("w1-") + 16 and int(i.removeprefix("w1-"), 16) >= 0 for i in ids)
    in_reference_order = [c.event_id for c in sorted(data.captures, key=lambda c: c.payment_ref)]
    assert in_reference_order != sorted(in_reference_order)


def test_all_currencies_appear() -> None:
    assert {c.currency for c in generate(1, 500).captures} == {"USD", "EUR", "JPY"}


def test_windows_with_separate_ranges_share_no_reference() -> None:
    assert not refs(generate(1, 100)) & refs(generate(1, 100, "w2", first_ref=201))


@pytest.mark.parametrize("seed", range(20))
def test_references_stay_within_twice_the_row_count(seed: int) -> None:
    data = generate(seed, 100, first_ref=1001)
    allowed = {make_ref(number) for number in range(1001, 1201)}

    assert {ref for ref in refs(data) if is_valid_ref(ref)} <= allowed


def test_problems_are_not_clustered_at_the_start_of_the_reference_range() -> None:
    data = generate(1, 500)
    flagged = {x.event_id for e in data.answer_key for x in e.evidence}
    flagged |= {capture.event_id for capture in data.waiting}
    first_refs = {make_ref(number) for number in range(1, 8)}
    flagged_refs = {f.payment_ref for f in facts(data) if f.event_id in flagged}

    assert not first_refs <= flagged_refs
