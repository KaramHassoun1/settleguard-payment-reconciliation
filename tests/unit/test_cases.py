from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest

from domain.models.case import (
    Case,
    CaseDecision,
    CaseState,
    approve_case,
    finish_case,
    give_up_case,
    mark_case,
    propose_cause,
    reject_case,
    resolve_case,
    retry_case,
    start_case_attempt,
    start_case_waiting,
)
from domain.models.case_proposal import CaseCause, CaseProposal, NoticeQuote
from domain.models.errors import CaseStateError
from domain.models.exception_group import CaseSubject, CaseTotals
from domain.models.payment_match import ExceptionReason

ANNA = CaseDecision("anna", datetime(2027, 1, 6, 9, 14, tzinfo=UTC))

QUOTES = (NoticeQuote("N-12", "From 1 January the fee for EUR is 3.1% + 0.30."),)
NEW_FEE = CaseProposal(CaseCause.FEE_CHANGE, QUOTES)
ADMITTED = CaseProposal(CaseCause.PROVIDER_ERROR, QUOTES)
NO_IDEA = CaseProposal(CaseCause.UNEXPLAINED, ())

# As it is stored first: no payment is marked yet.
PLANNED = Case(
    number=7,
    subject=CaseSubject("w5", date(2027, 1, 5), ExceptionReason.FEE_MISMATCH, "EUR"),
    payments=400,
    totals=(CaseTotals("EUR", 400, 4_000_000, 4_000_000, 136_000, 128_000),),
)
MARKED = replace(PLANNED, revision=1, marked=400)
WAITING = replace(MARKED, revision=2, state=CaseState.WAITING)
PROPOSED = replace(WAITING, revision=4, state=CaseState.PROPOSED, attempts=1, proposal=NEW_FEE)
APPROVED = replace(PROPOSED, revision=5, state=CaseState.APPROVED, decision=ANNA)

type Step = Callable[[Case], Case]

# Every step, with the states it is allowed in and where it leads from there.
STEPS: dict[str, tuple[Step, dict[CaseState, CaseState]]] = {
    "mark": (
        lambda case: mark_case(replace(case, marked=399), 1),
        {CaseState.PLANNED: CaseState.PLANNED},
    ),
    "start_waiting": (start_case_waiting, {CaseState.PLANNED: CaseState.WAITING}),
    "start_attempt": (start_case_attempt, {CaseState.WAITING: CaseState.WAITING}),
    "propose": (lambda case: propose_cause(case, NEW_FEE), {CaseState.WAITING: CaseState.PROPOSED}),
    "propose-unexplained": (
        lambda case: propose_cause(case, NO_IDEA),
        {CaseState.WAITING: CaseState.UNSOLVED},
    ),
    "give_up": (lambda case: give_up_case(case, "why"), {CaseState.WAITING: CaseState.UNSOLVED}),
    "resolve": (resolve_case, {CaseState.WAITING: CaseState.RESOLVED}),
    "approve": (lambda case: approve_case(case, ANNA), {CaseState.PROPOSED: CaseState.APPROVED}),
    "approve-without-posting": (
        lambda case: approve_case(replace(case, proposal=ADMITTED), ANNA),
        {CaseState.PROPOSED: CaseState.EXPLAINED},
    ),
    "finish": (finish_case, {CaseState.APPROVED: CaseState.SETTLED}),
    "reject": (lambda case: reject_case(case, ANNA), {CaseState.PROPOSED: CaseState.REJECTED}),
    "retry": (
        retry_case,
        {
            CaseState.UNSOLVED: CaseState.RETRIED,
            CaseState.REJECTED: CaseState.RETRIED,
            CaseState.EXPLAINED: CaseState.RETRIED,
        },
    ),
}


@pytest.mark.parametrize("state", CaseState)
@pytest.mark.parametrize("name", STEPS)
def test_a_step_leads_to_its_state_or_is_refused(name: str, state: CaseState) -> None:
    step, allowed = STEPS[name]
    case = replace(PROPOSED, state=state, revision=8)

    if state not in allowed:
        with pytest.raises(CaseStateError, match=rf"case 7 is {state}\b"):
            step(case)
        return

    after = step(case)
    assert after.state is allowed[state]
    assert after.revision == 9


def test_members_are_marked_bit_by_bit_until_the_case_waits() -> None:
    first = mark_case(PLANNED, 300)
    second = mark_case(first, 100)

    assert first == replace(PLANNED, revision=1, marked=300)
    assert second == replace(PLANNED, revision=2, marked=400)
    assert start_case_waiting(second) == replace(second, revision=3, state=CaseState.WAITING)


@pytest.mark.parametrize("members", [-3, 0, 101, 500])
def test_only_members_that_are_left_can_be_marked(members: int) -> None:
    with pytest.raises(ValueError, match=f"cannot mark {members} .* of case 7, .* 100 are left"):
        mark_case(replace(PLANNED, marked=300), members)


@pytest.mark.parametrize("marked", [0, 399])
def test_a_case_does_not_wait_before_all_its_members_are_marked(marked: int) -> None:
    with pytest.raises(
        CaseStateError, match=f"case 7 is planned: {marked} of 400 members are marked"
    ):
        start_case_waiting(replace(PLANNED, marked=marked))


def test_attempts_are_counted() -> None:
    first = start_case_attempt(WAITING)

    assert first == replace(WAITING, revision=3, attempts=1)
    assert start_case_attempt(first) == replace(WAITING, revision=4, attempts=2)


def test_a_proposal_is_kept() -> None:
    assert propose_cause(WAITING, NEW_FEE) == replace(
        WAITING, revision=3, state=CaseState.PROPOSED, proposal=NEW_FEE
    )


def test_an_unsolved_case_shows_whether_the_model_answered() -> None:
    answered = propose_cause(WAITING, NO_IDEA)
    ended = give_up_case(WAITING, "12 calls were not enough")

    assert answered == replace(
        WAITING, revision=3, state=CaseState.UNSOLVED, proposal=NO_IDEA, note=""
    )
    assert ended == replace(
        WAITING,
        revision=3,
        state=CaseState.UNSOLVED,
        proposal=None,
        note="12 calls were not enough",
    )


def test_a_decision_is_kept_to_the_end() -> None:
    approved = approve_case(PROPOSED, ANNA)

    assert approved == APPROVED
    assert finish_case(approved) == replace(APPROVED, revision=6, state=CaseState.SETTLED)
    assert reject_case(PROPOSED, ANNA) == replace(APPROVED, state=CaseState.REJECTED)


@pytest.mark.parametrize(
    ("at", "error"),
    [
        pytest.param(ANNA.at.replace(tzinfo=None), ValueError, id="no-zone"),
        pytest.param(
            ANNA.at.astimezone(timezone(timedelta(hours=1))), ValueError, id="another-zone"
        ),
        pytest.param(ANNA.at.date(), TypeError, id="no-time"),
        pytest.param("2027-01-06T09:14:00+00:00", TypeError, id="text"),
    ],
)
def test_the_time_of_a_decision_is_in_utc(at: Any, error: type[Exception]) -> None:
    with pytest.raises(error, match="at must be"):
        CaseDecision("anna", at)


def test_a_case_without_a_proposal_cannot_be_approved() -> None:
    with pytest.raises(CaseStateError, match="case 7 is proposed: it has no proposal"):
        approve_case(replace(PROPOSED, proposal=None), ANNA)


def test_a_retried_case_keeps_what_was_found() -> None:
    rejected = reject_case(PROPOSED, ANNA)

    assert retry_case(rejected) == replace(rejected, revision=6, state=CaseState.RETRIED)
