"""Closing a window in parts and posting each part, on in-memory ports."""

import random
from collections.abc import Iterable
from dataclasses import replace

import pytest

from settleguard.application.codec import part_from_json, part_to_json
from settleguard.application.parts import Part, split
from settleguard.application.ports import Fact, FactStore, OutgoingMessage
from settleguard.application.windows import close_in_parts, close_window, post_part, record_fact
from settleguard.domain.errors import FactConflict, PostingConflict, WindowOverflow
from settleguard.domain.events import PaymentCaptured, WindowClosed
from settleguard.domain.journal import capture_entry
from settleguard.domain.refs import make_ref
from settleguard.synthetic.generator import Dataset, generate
from tests.fakes import (
    AddsBeforeClosing,
    InMemoryFactStore,
    InMemoryLedger,
    Interrupted,
    InterruptedLedger,
    LosesFacts,
    RecordingSender,
    digest_of,
    facts_of,
    is_empty,
    stored,
)

FACTS_PER_PART = 7
DATA = generate(2, 20)
PARTS = split(DATA.close, FACTS_PER_PART)
LATE = PaymentCaptured("late", "w1", make_ref(9999), 500, "USD", 10)


def close(facts: FactStore, event: WindowClosed = DATA.close) -> list[Part] | None:
    """The parts that a close sends, or None if it has to wait."""
    sender = RecordingSender()
    if not close_in_parts(facts, sender, event, FACTS_PER_PART):
        assert sender.messages == []
        return None
    parts = [part_from_json(message.body) for message in sender.messages]
    # Nothing but the part itself: no delay and no attributes.
    assert sender.messages == [OutgoingMessage(part_to_json(part)) for part in parts]
    return parts


def closed(data: Dataset = DATA) -> InMemoryFactStore:
    facts = stored(facts_of(data))
    assert close(facts, data.close)
    return facts


def digest_in_one_go(data: Dataset = DATA) -> str:
    ledger = InMemoryLedger()
    assert close_window(stored(facts_of(data)), ledger, data.close, workers=1)
    return digest_of(ledger)


@pytest.mark.parametrize("seed", range(10))
def test_posting_every_part_in_any_order_gives_the_ledger_of_close_window(seed: int) -> None:
    data = generate(seed, 40)
    rng = random.Random(seed)
    facts, ledger = stored(rng.sample(facts_of(data), len(facts_of(data)))), InMemoryLedger()

    parts = close(facts, data.close)
    assert parts == split(data.close, FACTS_PER_PART)
    assert len(parts) > 5
    assert is_empty(ledger)
    for part in rng.sample(parts, len(parts)):
        post_part(facts, ledger, part)

    assert digest_of(ledger) == digest_in_one_go(data)
    assert facts.posted_parts("w1") == set(parts)


# Closing


@pytest.mark.parametrize("missing", [DATA.captures[0], DATA.rows[0]])
def test_a_window_with_a_missing_fact_sends_nothing(missing: Fact) -> None:
    facts = stored(fact for fact in facts_of(DATA) if fact != missing)
    assert close(facts) is None
    assert facts.closed_window("w1") is None

    record_fact(facts, missing)
    assert close(facts) == PARTS
    assert facts.closed_window("w1") == DATA.close


def refuse_to_close(facts: FactStore, event: WindowClosed, error: type[Exception]) -> None:
    sender = RecordingSender()
    with pytest.raises(error):
        close_in_parts(facts, sender, event, FACTS_PER_PART)
    assert sender.messages == []


def test_more_facts_than_expected_send_nothing() -> None:
    facts = stored([*facts_of(DATA), LATE])
    refuse_to_close(facts, DATA.close, WindowOverflow)
    assert facts.closed_window("w1") is None


def test_an_extra_fact_accepted_just_before_the_close_sends_nothing() -> None:
    facts = AddsBeforeClosing(LATE)
    for fact in facts_of(DATA):
        record_fact(facts, fact)
    for _ in range(2):
        refuse_to_close(facts, DATA.close, WindowOverflow)
    assert LATE in facts.load("w1")[0]


def test_facts_lost_after_closing_send_nothing() -> None:
    facts = LosesFacts()
    for fact in facts_of(DATA):
        record_fact(facts, fact)
    refuse_to_close(facts, DATA.close, RuntimeError)


def test_closing_again_with_other_counts_sends_nothing() -> None:
    other = replace(DATA.close, expected_captures=DATA.close.expected_captures + 1)
    refuse_to_close(closed(), other, FactConflict)


def test_a_repeated_close_sends_only_the_parts_not_posted_yet() -> None:
    facts, ledger = stored(facts_of(DATA)), InMemoryLedger()
    assert close(facts) == PARTS
    assert close(facts) == PARTS

    for part in (PARTS[2], PARTS[0]):
        post_part(facts, ledger, part)
    remaining = [PARTS[1], *PARTS[3:]]
    assert close(facts) == remaining

    for part in remaining:
        post_part(facts, ledger, part)
    assert close(facts) == []


# Posting


def test_a_part_of_an_open_window_is_refused() -> None:
    facts, ledger = stored(facts_of(DATA)), InMemoryLedger()
    with pytest.raises(RuntimeError):
        post_part(facts, ledger, PARTS[0])
    assert is_empty(ledger)
    assert facts.posted_parts("w1") == set()


def test_a_posted_part_is_not_posted_again() -> None:
    facts, ledger = closed(), InterruptedLedger(stop_at=0)
    post_part(facts, ledger, PARTS[0])
    writes = ledger.writes
    assert writes > 0
    post_part(facts, ledger, PARTS[0])
    assert ledger.writes == writes


def post_all(facts: FactStore, ledger: InterruptedLedger, parts: Iterable[Part]) -> int:
    """Post every part on one thread, again after a stop. Returns how many stops there were."""
    stops = 0
    for part in parts:
        try:
            post_part(facts, ledger, part, workers=1)
        except Interrupted:
            stops += 1
            assert part not in facts.posted_parts(part.window_id)
            post_part(facts, ledger, part, workers=1)
        assert part in facts.posted_parts(part.window_id)
    return stops


def test_a_part_stopped_at_any_write_is_not_recorded_and_can_be_rerun() -> None:
    whole = InterruptedLedger(stop_at=0)
    assert post_all(closed(), whole, PARTS) == 0
    assert whole.writes > 20

    for stop_at in range(1, whole.writes + 1):
        ledger = InterruptedLedger(stop_at)
        assert post_all(closed(), ledger, PARTS) == 1
        assert digest_of(ledger) == digest_of(whole)
    assert digest_of(whole) == digest_in_one_go()


def test_a_conflict_in_one_part_leaves_the_others_to_post() -> None:
    facts, ledger = closed(), InMemoryLedger()
    taken = DATA.captures[0]
    earlier = capture_entry(replace(taken, event_id="earlier", window_id="w0"))
    ledger.post(earlier)

    [stopped] = [part for part in PARTS if part.holds(taken.payment_ref)]
    with pytest.raises(PostingConflict):
        post_part(facts, ledger, stopped)
    others = [part for part in PARTS if part != stopped]
    for part in others:
        post_part(facts, ledger, part)

    assert facts.posted_parts("w1") == set(others)
    captured = {entry.payment_ref for entry in ledger.entries() if entry.kind == "capture"}
    assert captured >= {c.payment_ref for c in DATA.captures if not stopped.holds(c.payment_ref)}
    assert earlier in ledger.entries()
    # What is left is sent again when the close event is.
    assert close(facts) == [stopped]
