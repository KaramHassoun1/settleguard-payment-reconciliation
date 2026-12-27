"""What every implementation of the FactStore port must do."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from settleguard.application.ports import Fact, FactStore
from settleguard.domain.errors import FactConflict
from settleguard.domain.events import PaymentCaptured, SettlementRow, WindowClosed
from settleguard.domain.refs import make_ref

CAPTURE = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
ROW = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
CLOSE = WindowClosed("close", "w1", 1, 1)


@pytest.mark.parametrize("fact", [CAPTURE, ROW])
def test_a_fact_is_new_once(facts: FactStore, fact: Fact) -> None:
    assert not facts.contains(fact)
    assert facts.add(fact) is True
    assert facts.contains(fact)
    assert facts.add(fact) is False
    assert sum(facts.counts("w1")) == 1


def test_eight_racing_adds_are_new_once(facts: FactStore) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(facts.add, [CAPTURE] * 8))
    assert results.count(True) == 1
    assert facts.counts("w1") == (1, 0)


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
    facts: FactStore, stored: Fact, other: Fact
) -> None:
    facts.add(stored)
    before = facts.load("w1")
    with pytest.raises(FactConflict):
        facts.add(other)
    with pytest.raises(FactConflict):
        facts.contains(other)
    assert facts.load("w1") == before


def test_a_removed_fact_is_gone_and_can_be_added_again(facts: FactStore) -> None:
    facts.add(CAPTURE)
    facts.add(ROW)
    facts.remove(CAPTURE)
    assert facts.counts("w1") == (0, 1)
    assert not facts.contains(CAPTURE)
    facts.remove(CAPTURE)
    assert facts.add(CAPTURE) is True


def test_facts_are_read_back_for_their_own_window_only(facts: FactStore) -> None:
    captures = [replace(CAPTURE, event_id=f"c{n}", payment_ref=make_ref(n)) for n in range(40)]
    # Rows keep whatever the provider claims.
    rows = [replace(ROW, event_id=f"r{n}", net_minor=-n, payment_ref="") for n in range(30)]
    elsewhere = replace(CAPTURE, window_id="w2", amount_minor=5000)
    everything: list[Fact] = [*captures, *rows, elsewhere]
    assert all([facts.add(fact) for fact in everything])

    assert facts.counts("w1") == (40, 30)
    loaded_captures, loaded_rows = facts.load("w1")
    assert len(loaded_captures) == 40 and set(loaded_captures) == set(captures)
    assert len(loaded_rows) == 30 and set(loaded_rows) == set(rows)
    assert facts.counts("w2") == (1, 0)
    assert facts.load("w2") == ([elsewhere], [])
    assert facts.counts("w3") == (0, 0)
    assert facts.load("w3") == ([], [])


def test_a_window_is_closed_once(facts: FactStore) -> None:
    assert facts.closed_window("w1") is None
    facts.mark_closed(CLOSE)
    facts.mark_closed(CLOSE)
    facts.mark_closed(replace(CLOSE, event_id="again"))
    assert facts.closed_window("w1") == CLOSE
    assert facts.closed_window("w2") is None
    assert facts.counts("w1") == (0, 0)


@pytest.mark.parametrize(
    "other", [replace(CLOSE, expected_captures=2), replace(CLOSE, expected_rows=2)]
)
def test_closing_with_other_counts_is_a_conflict(facts: FactStore, other: WindowClosed) -> None:
    facts.mark_closed(CLOSE)
    with pytest.raises(FactConflict):
        facts.mark_closed(other)
    assert facts.closed_window("w1") == CLOSE
