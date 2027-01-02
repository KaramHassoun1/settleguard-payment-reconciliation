"""What every ledger must do, in all of its roles."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from domain.models.events import Evidence, PaymentCaptured, SettlementRow
from domain.models.journal import Entry, Line, capture_entry, settlement_entry
from domain.models.matching import Match, ReasonCode, ReconException
from domain.models.payments import Card, CaseRef, Change, Closing, capture_payment, settle
from domain.models.refs import make_ref
from tests.assembly import AnyLedger
from tests.fakes import contents

C1 = PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30)
R1 = SettlementRow("r1", "w1", make_ref(1), 1000, 30, 970, "USD")
C1_R1 = (C1.evidence, R1.evidence)

CAPTURE = capture_payment(Card(make_ref(1)), C1, date(2027, 1, 1), has_rows=True)
SETTLEMENT = settle(CAPTURE.after, Match(C1, R1))


def with_other_amounts(entry: Entry) -> Entry:
    lines = tuple(replace(line, amount_minor=line.amount_minor * 2) for line in entry.lines)
    return replace(entry, lines=lines)


def with_other_evidence(entry: Entry) -> Entry:
    return replace(entry, evidence=(Evidence("w1", "other"),))


def by_id(entries: list[Entry]) -> list[Entry]:
    return sorted(entries, key=lambda e: e.entry_id)


def test_entries_are_read_back_as_posted(ledger: AnyLedger) -> None:
    assert ledger.apply(CAPTURE) is True
    assert ledger.apply(SETTLEMENT) is True
    assert by_id(ledger.entries()) == [capture_entry(C1), settlement_entry(Match(C1, R1))]


def test_evidence_from_two_windows_is_read_back_as_written(ledger: AnyLedger) -> None:
    match = Match(C1, replace(R1, window_id="w2"))
    exception = ReconException("w2", ReasonCode.FEE_MISMATCH, (C1.evidence, match.row.evidence))
    ledger.apply(CAPTURE)
    ledger.apply(settle(CAPTURE.after, match))
    ledger.open(exception)
    [settlement] = [entry for entry in ledger.entries() if entry.kind == "settlement"]
    assert settlement.evidence == (Evidence("w1", "c1"), Evidence("w2", "r1"))
    assert ledger.exceptions() == [exception]


def test_a_second_post_changes_nothing(ledger: AnyLedger) -> None:
    ledger.apply(CAPTURE)
    ledger.apply(SETTLEMENT)
    before = contents(ledger)
    assert ledger.apply(SETTLEMENT) is False
    assert ledger.apply(CAPTURE) is False
    assert contents(ledger) == before
    assert len(ledger.entries()) == 2


def test_eight_racing_posts_write_once(ledger: AnyLedger) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(ledger.apply, [CAPTURE] * 8))
    assert results.count(True) == 1
    assert results.count(False) == 7
    assert len(ledger.entries()) == 1


@pytest.mark.parametrize("change", [with_other_amounts, with_other_evidence])
@pytest.mark.parametrize("settled", [False, True])
def test_an_entry_is_never_replaced_by_one_with_its_id(
    ledger: AnyLedger, change: Callable[[Entry], Entry], settled: bool
) -> None:
    ledger.apply(CAPTURE)
    if settled:
        ledger.apply(SETTLEMENT)
    before = contents(ledger)
    # From the card as it is, so that only the entry can stop it.
    card = ledger.card(make_ref(1))
    entry = settlement_entry(Match(C1, R1)) if settled else capture_entry(C1)
    again = Change(card, replace(card, revision=card.revision + 1), entry=change(entry))
    assert ledger.apply(again) is False
    assert contents(ledger) == before


def test_settlement_without_a_capture_writes_nothing(ledger: AnyLedger) -> None:
    assert ledger.apply(SETTLEMENT) is False
    assert not any(contents(ledger))


@pytest.mark.parametrize("settled", [False, True])
def test_a_payment_changes_state_once_whatever_the_entry_id(
    ledger: AnyLedger, settled: bool
) -> None:
    ledger.apply(CAPTURE)
    if settled:
        ledger.apply(SETTLEMENT)
    before = contents(ledger)
    change = SETTLEMENT if settled else CAPTURE
    assert change.entry is not None
    another = replace(change, entry=replace(change.entry, entry_id="another"))
    assert ledger.apply(another) is False
    assert contents(ledger) == before


def test_payment_status_follows_the_entries(ledger: AnyLedger) -> None:
    assert ledger.payment_statuses() == {}
    ledger.apply(CAPTURE)
    assert ledger.payment_statuses() == {make_ref(1): "CAPTURED"}
    ledger.apply(SETTLEMENT)
    assert ledger.payment_statuses() == {make_ref(1): "SETTLED"}


def test_exceptions_are_stored_once(ledger: AnyLedger) -> None:
    fee = ReconException("w1", ReasonCode.FEE_MISMATCH, C1_R1)
    missing = ReconException("w1", ReasonCode.MISSING_IN_SETTLEMENT, (Evidence("w1", "c2"),))
    for exception in (fee, missing, fee):
        ledger.open(exception)
    assert sorted(ledger.exceptions(), key=lambda e: e.reason) == [fee, missing]


def test_an_exception_with_thousands_of_ids_is_read_back_whole(ledger: AnyLedger) -> None:
    # Both IDs as long as an event may have them.
    window_id = "w" * 128
    evidence = tuple(Evidence(window_id, f"{n:05}".ljust(128, "x")) for n in range(5000))
    big = ReconException("w1", ReasonCode.DUPLICATE_ROW, evidence)
    small = ReconException("w1", ReasonCode.FEE_MISMATCH, C1_R1)
    for exception in (big, small, big):
        ledger.open(exception)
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


def test_a_closing_names_the_event_or_the_case_that_brought_it(ledger: AnyLedger) -> None:
    by_case = Closing(FEE, closed_by=CaseRef(7))
    for closing in (by_case, CAPTURE_CAME, replace(by_case, closed_by=CaseRef(8))):
        ledger.close(closing)
    closed = sorted(ledger.closed_exceptions(), key=lambda c: c.exception.reason)
    assert closed == [by_case, CAPTURE_CAME]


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


def test_amounts_stay_exact(ledger: AnyLedger) -> None:
    big = 2**63 + 1  # beyond what a float can hold
    lines = (
        Line("provider_receivable", "D", big, "JPY"),
        Line("merchant_payable", "C", big, "JPY"),
    )
    ledger.apply(replace(CAPTURE, entry=replace(capture_entry(C1), lines=lines)))
    assert [line.amount_minor for line in ledger.entries()[0].lines] == [big, big]
