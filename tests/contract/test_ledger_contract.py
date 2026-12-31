"""What every ledger must do, in all of its roles."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from application.ports import PostResult
from domain.errors import PostingConflict
from domain.events import Evidence
from domain.journal import Entry, Line
from domain.matching import ReasonCode, ReconException
from domain.payments import Closing
from tests.assembly import AnyLedger
from tests.fakes import digest_of

C1_R1 = (Evidence("w1", "c1"), Evidence("w1", "r1"))


def with_other_amounts(entry: Entry) -> Entry:
    lines = tuple(replace(line, amount_minor=line.amount_minor * 2) for line in entry.lines)
    return replace(entry, lines=lines)


def with_other_evidence(entry: Entry) -> Entry:
    return replace(entry, evidence=(Evidence("w1", "other"),))


def test_entries_are_read_back_as_posted(ledger: AnyLedger, cap: Entry, stl: Entry) -> None:
    ledger.post(cap)
    ledger.post(stl)
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == [cap, stl]


def test_evidence_from_two_windows_is_read_back_as_written(
    ledger: AnyLedger, cap: Entry, stl: Entry
) -> None:
    across = (Evidence("w1", "c1"), Evidence("w2", "r1"))
    settlement = replace(stl, evidence=across)
    exception = ReconException("w2", ReasonCode.FEE_MISMATCH, across)
    ledger.post(cap)
    ledger.post(settlement)
    ledger.put_exception(exception)
    assert sorted(ledger.entries(), key=lambda e: e.entry_id) == [cap, settlement]
    assert ledger.exceptions() == [exception]


def test_second_post_is_a_no_op(ledger: AnyLedger, cap: Entry, stl: Entry) -> None:
    assert ledger.post(cap) is PostResult.POSTED
    assert ledger.post(stl) is PostResult.POSTED
    before = digest_of(ledger)
    assert ledger.post(stl) is PostResult.ALREADY_POSTED
    assert ledger.post(cap) is PostResult.ALREADY_POSTED
    assert digest_of(ledger) == before
    assert len(ledger.entries()) == 2


def test_eight_racing_posts_write_once(ledger: AnyLedger, cap: Entry) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(ledger.post, [cap] * 8))
    assert results.count(PostResult.POSTED) == 1
    assert results.count(PostResult.ALREADY_POSTED) == 7
    assert len(ledger.entries()) == 1


@pytest.mark.parametrize("change", [with_other_amounts, with_other_evidence])
@pytest.mark.parametrize("settled", [False, True])
def test_same_id_with_other_content_is_a_conflict(
    ledger: AnyLedger, cap: Entry, stl: Entry, change: Callable[[Entry], Entry], settled: bool
) -> None:
    ledger.post(cap)
    if settled:
        ledger.post(stl)
    before = digest_of(ledger)
    with pytest.raises(PostingConflict):
        ledger.post(change(stl if settled else cap))
    assert digest_of(ledger) == before


def test_settlement_without_a_capture_writes_nothing(ledger: AnyLedger, stl: Entry) -> None:
    with pytest.raises(PostingConflict):
        ledger.post(stl)
    assert ledger.entries() == []
    assert ledger.payment_statuses() == {}


@pytest.mark.parametrize("settled", [False, True])
def test_a_payment_changes_state_once_whatever_the_entry_id(
    ledger: AnyLedger, cap: Entry, stl: Entry, settled: bool
) -> None:
    ledger.post(cap)
    if settled:
        ledger.post(stl)
    before = digest_of(ledger)
    with pytest.raises(PostingConflict):
        ledger.post(replace(stl if settled else cap, entry_id="another"))
    assert digest_of(ledger) == before


def test_payment_status_follows_the_entries(ledger: AnyLedger, cap: Entry, stl: Entry) -> None:
    assert ledger.payment_statuses() == {}
    ledger.post(cap)
    assert ledger.payment_statuses() == {cap.payment_ref: "CAPTURED"}
    ledger.post(stl)
    assert ledger.payment_statuses() == {cap.payment_ref: "SETTLED"}


def test_exceptions_are_stored_once(ledger: AnyLedger) -> None:
    fee = ReconException("w1", ReasonCode.FEE_MISMATCH, C1_R1)
    missing = ReconException("w1", ReasonCode.MISSING_IN_SETTLEMENT, (Evidence("w1", "c2"),))
    for exception in (fee, missing, fee):
        ledger.put_exception(exception)
    assert sorted(ledger.exceptions(), key=lambda e: e.reason) == [fee, missing]


def test_an_exception_with_thousands_of_ids_is_read_back_whole(ledger: AnyLedger) -> None:
    # Both IDs as long as an event may have them.
    window_id = "w" * 128
    evidence = tuple(Evidence(window_id, f"{n:05}".ljust(128, "x")) for n in range(5000))
    big = ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence)
    small = ReconException("w1", ReasonCode.FEE_MISMATCH, C1_R1)
    for exception in (big, small, big):
        ledger.put_exception(exception)
    assert sorted(ledger.exceptions(), key=lambda e: len(e.evidence)) == [small, big]


FEE = ReconException("w1", ReasonCode.FEE_MISMATCH, C1_R1)
UNKNOWN = ReconException("w1", ReasonCode.MISSING_IN_LEDGER, (Evidence("w1", "r2"),))
CAPTURE_CAME = Closing(UNKNOWN, closed_by=Evidence("w2", "c2"))


def test_an_exception_is_open_until_it_is_closed(ledger: AnyLedger) -> None:
    ledger.open(FEE)
    ledger.open(UNKNOWN)
    assert sorted(ledger.exceptions(), key=lambda e: e.reason) == [FEE, UNKNOWN]
    assert ledger.closed_exceptions() == []

    ledger.close(CAPTURE_CAME)

    assert ledger.exceptions() == [FEE]
    assert ledger.closed_exceptions() == [CAPTURE_CAME]


def test_opening_and_closing_twice_changes_nothing(ledger: AnyLedger) -> None:
    for _ in range(2):
        ledger.open(UNKNOWN)
    assert ledger.exceptions() == [UNKNOWN]
    for _ in range(2):
        ledger.close(CAPTURE_CAME)
    ledger.open(UNKNOWN)
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [CAPTURE_CAME]


def test_a_close_can_come_before_the_exception(ledger: AnyLedger) -> None:
    ledger.close(CAPTURE_CAME)
    assert ledger.closed_exceptions() == [CAPTURE_CAME]
    ledger.open(UNKNOWN)
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [CAPTURE_CAME]


def test_the_first_close_is_final(ledger: AnyLedger) -> None:
    ledger.open(UNKNOWN)
    ledger.close(CAPTURE_CAME)
    ledger.close(replace(CAPTURE_CAME, closed_by=Evidence("w3", "c3")))
    assert ledger.closed_exceptions() == [CAPTURE_CAME]


def test_opening_and_closing_at_once_ends_closed(ledger: AnyLedger) -> None:
    with ThreadPoolExecutor(8) as pool:
        for done in [
            pool.submit(ledger.close, CAPTURE_CAME) if n % 2 else pool.submit(ledger.open, UNKNOWN)
            for n in range(8)
        ]:
            done.result()
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [CAPTURE_CAME]


def test_an_exception_with_thousands_of_ids_can_be_closed(ledger: AnyLedger) -> None:
    evidence = tuple(Evidence("w1", f"{n:05}") for n in range(2500))
    big = ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence)
    ledger.open(big)
    assert ledger.exceptions() == [big]
    closing = Closing(big, closed_by=Evidence("w2", "c2"))
    ledger.close(closing)
    assert ledger.exceptions() == []
    assert ledger.closed_exceptions() == [closing]


def test_amounts_stay_exact(ledger: AnyLedger, cap: Entry) -> None:
    big = 2**63 + 1  # beyond what a float can hold
    lines = (
        Line("provider_receivable", "D", big, "JPY"),
        Line("merchant_payable", "C", big, "JPY"),
    )
    ledger.post(replace(cap, lines=lines))
    assert [line.amount_minor for line in ledger.entries()[0].lines] == [big, big]
