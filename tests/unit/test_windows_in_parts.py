"""Closing a window in parts and posting each part, on in-memory ports."""

import random
from collections.abc import Iterable
from dataclasses import replace

import pytest

from domain.models.errors import FactConflictError, PostingConflictError, WindowOverflowError
from domain.models.events import PaymentCapturedEvent, WindowClosedEvent
from domain.models.fact import Fact
from domain.models.message import OutgoingMessage
from domain.models.message_codec import part_from_json, part_to_json
from domain.models.payment_ref import make_ref
from domain.models.window_part import WindowPart, split_window
from domain.services.fact_recording_service import FactRecordingService
from synthetic.generator import Dataset, generate
from tests.assembly import (
    AnyFactStore,
    build_window_closing_in_parts_service,
    build_window_closing_service,
    build_window_part_posting_service,
)
from tests.fakes import (
    AddsBeforeClosing,
    FactInMemoryAdapter,
    Interrupted,
    InterruptedLedger,
    LedgerInMemoryAdapter,
    LosesFacts,
    MessageInMemoryAdapter,
    RefusingLedger,
    digest_of,
    facts_of,
    is_empty,
    stored,
)

FACTS_PER_PART = 7
DATA = generate(2, 20)
PARTS = split_window(DATA.close, FACTS_PER_PART)
LATE = PaymentCapturedEvent("late", "w1", make_ref(9999), 500, "USD", 10)


def close(facts: AnyFactStore, event: WindowClosedEvent = DATA.close) -> list[WindowPart] | None:
    """The parts that a close sends, or None if it has to wait."""
    sender = MessageInMemoryAdapter()
    if not build_window_closing_in_parts_service(facts, sender, FACTS_PER_PART).close_window(event):
        assert sender.messages == []
        return None
    parts = [part_from_json(message.body) for message in sender.messages]
    # Nothing but the part itself: no delay and no attributes.
    assert sender.messages == [OutgoingMessage(part_to_json(part)) for part in parts]
    return parts


def closed(data: Dataset = DATA) -> FactInMemoryAdapter:
    facts = stored(facts_of(data))
    assert close(facts, data.close)
    return facts


def digest_in_one_go(data: Dataset = DATA) -> str:
    ledger = LedgerInMemoryAdapter()
    assert build_window_closing_service(stored(facts_of(data)), ledger, workers=1).close_window(
        data.close
    )
    return digest_of(ledger)


@pytest.mark.parametrize("seed", range(10))
def test_posting_every_part_in_any_order_gives_the_ledger_of_close_window(seed: int) -> None:
    data = generate(seed, 40)
    rng = random.Random(seed)
    facts, ledger = stored(rng.sample(facts_of(data), len(facts_of(data)))), LedgerInMemoryAdapter()

    parts = close(facts, data.close)
    assert parts == split_window(data.close, FACTS_PER_PART)
    assert len(parts) > 5
    assert is_empty(ledger)
    for part in rng.sample(parts, len(parts)):
        build_window_part_posting_service(facts, ledger).post_part(part)

    assert digest_of(ledger) == digest_in_one_go(data)
    assert facts.list_posted_parts("w1") == set(parts)


# Closing


@pytest.mark.parametrize("missing", [DATA.captures[0], DATA.rows[0]])
def test_a_window_with_a_missing_fact_sends_nothing(missing: Fact) -> None:
    facts = stored(fact for fact in facts_of(DATA) if fact != missing)
    assert close(facts) is None
    assert facts.find_window_closed_event("w1") is None

    FactRecordingService(facts).record_fact(missing)
    assert close(facts) == PARTS
    assert facts.find_window_closed_event("w1") == DATA.close


def refuse_to_close(facts: AnyFactStore, event: WindowClosedEvent, error: type[Exception]) -> None:
    sender = MessageInMemoryAdapter()
    with pytest.raises(error):
        build_window_closing_in_parts_service(facts, sender, FACTS_PER_PART).close_window(event)
    assert sender.messages == []


def test_more_facts_than_expected_send_nothing() -> None:
    facts = stored([*facts_of(DATA), LATE])
    refuse_to_close(facts, DATA.close, WindowOverflowError)
    assert facts.find_window_closed_event("w1") is None


def test_an_extra_fact_accepted_just_before_the_close_sends_nothing() -> None:
    facts = AddsBeforeClosing(LATE)
    for fact in facts_of(DATA):
        FactRecordingService(facts).record_fact(fact)
    for _ in range(2):
        refuse_to_close(facts, DATA.close, WindowOverflowError)
    assert LATE in facts.list_facts_for_window("w1")[0]


def test_facts_lost_after_closing_send_nothing() -> None:
    facts = LosesFacts()
    for fact in facts_of(DATA):
        FactRecordingService(facts).record_fact(fact)
    refuse_to_close(facts, DATA.close, RuntimeError)


def test_closing_again_with_other_counts_sends_nothing() -> None:
    other = replace(DATA.close, expected_captures=DATA.close.expected_captures + 1)
    refuse_to_close(closed(), other, FactConflictError)


def test_a_repeated_close_sends_only_the_parts_not_posted_yet() -> None:
    facts, ledger = stored(facts_of(DATA)), LedgerInMemoryAdapter()
    assert close(facts) == PARTS
    assert close(facts) == PARTS

    for part in (PARTS[2], PARTS[0]):
        build_window_part_posting_service(facts, ledger).post_part(part)
    remaining = [PARTS[1], *PARTS[3:]]
    assert close(facts) == remaining

    for part in remaining:
        build_window_part_posting_service(facts, ledger).post_part(part)
    assert close(facts) == []


# Posting


def test_a_part_of_an_open_window_is_refused() -> None:
    facts, ledger = stored(facts_of(DATA)), LedgerInMemoryAdapter()
    with pytest.raises(RuntimeError):
        build_window_part_posting_service(facts, ledger).post_part(PARTS[0])
    assert is_empty(ledger)
    assert facts.list_posted_parts("w1") == set()


def test_a_posted_part_is_not_posted_again() -> None:
    facts, ledger = closed(), InterruptedLedger(stop_at=0)
    build_window_part_posting_service(facts, ledger).post_part(PARTS[0])
    writes = ledger.writes
    assert writes > 0
    build_window_part_posting_service(facts, ledger).post_part(PARTS[0])
    assert ledger.writes == writes


def post_all(facts: AnyFactStore, ledger: InterruptedLedger, parts: Iterable[WindowPart]) -> int:
    """Post every part on one thread, again after a stop. Returns how many stops there were."""
    stops = 0
    for part in parts:
        try:
            build_window_part_posting_service(facts, ledger, workers=1).post_part(part)
        except Interrupted:
            stops += 1
            assert part not in facts.list_posted_parts(part.window_id)
            build_window_part_posting_service(facts, ledger, workers=1).post_part(part)
        assert part in facts.list_posted_parts(part.window_id)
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
    taken = DATA.captures[0]
    facts, ledger = closed(), RefusingLedger(taken.payment_ref)

    [stopped] = [part for part in PARTS if part.holds(taken.payment_ref)]
    with pytest.raises(PostingConflictError):
        build_window_part_posting_service(facts, ledger).post_part(stopped)
    others = [part for part in PARTS if part != stopped]
    for part in others:
        build_window_part_posting_service(facts, ledger).post_part(part)

    assert facts.list_posted_parts("w1") == set(others)
    captured = {entry.payment_ref for entry in ledger.list_entries() if entry.kind == "capture"}
    assert captured >= {c.payment_ref for c in DATA.captures if not stopped.holds(c.payment_ref)}
    assert taken.payment_ref not in captured
    # What is left is sent again when the close event is.
    assert close(facts) == [stopped]
