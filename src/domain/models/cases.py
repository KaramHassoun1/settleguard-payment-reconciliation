"""A case: similar exceptions of one window, from the plan to what a person decides.

Pure: a step takes a case and returns it as it is afterwards, one revision later. It raises
WrongState if the case is in a state that does not allow the step.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from domain.models.errors import WrongState
from domain.models.grouping import Subject, Totals
from domain.models.proposals import Cause, Proposal, posts


class CaseState(StrEnum):
    PLANNED = "planned"  # its members are being marked
    WAITING = "waiting"  # for the agent
    PROPOSED = "proposed"
    APPROVED = "approved"  # its payments are being settled
    SETTLED = "settled"
    EXPLAINED = "explained"  # approved, and there was nothing to post
    REJECTED = "rejected"
    UNSOLVED = "unsolved"
    RESOLVED = "resolved"  # every exception was closed in the meantime
    RETRIED = "retried"  # its open exceptions are free for the next run


@dataclass(frozen=True, slots=True)
class Decision:
    """Who approved or rejected a case, and when."""

    by: str
    at: datetime  # in UTC

    def __post_init__(self) -> None:
        if not isinstance(self.at, datetime):
            raise TypeError(f"at must be a datetime, not {type(self.at).__name__}")
        if self.at.utcoffset() != timedelta(0):  # None without a zone
            raise ValueError(f"at must be in UTC: {self.at}")


@dataclass(frozen=True, slots=True)
class Case:
    number: int
    subject: Subject
    payments: int  # all members, also those of a currency that has no totals
    totals: tuple[Totals, ...]
    # Counts the changes, so that a store can tell whether a case has moved since it was read.
    revision: int = 0
    state: CaseState = CaseState.PLANNED
    marked: int = 0  # members marked so far
    attempts: int = 0
    proposal: Proposal | None = None
    decision: Decision | None = None
    note: str = ""  # why it is unsolved, if the model gave no answer


def mark(case: Case, members: int) -> Case:
    """Count so many more members as marked. Raises ValueError for more than are left, or none."""
    after = _step(case, CaseState.PLANNED)
    left = case.payments - case.marked
    if not 1 <= members <= left:
        raise ValueError(
            f"cannot mark {members} members of case {case.number}, of which {left} are left"
        )
    return replace(after, marked=case.marked + members)


def start_waiting(case: Case) -> Case:
    after = _step(case, CaseState.PLANNED)
    if case.marked < case.payments:
        raise _refusal(case, f"{case.marked} of {case.payments} members are marked")
    return replace(after, state=CaseState.WAITING)


def start_attempt(case: Case) -> Case:
    return replace(_step(case, CaseState.WAITING), attempts=case.attempts + 1)


def propose(case: Case, proposal: Proposal) -> Case:
    """Keep the answer of the model. With `unexplained` the case is unsolved."""
    unsolved = proposal.cause is Cause.UNEXPLAINED
    return replace(
        _step(case, CaseState.WAITING),
        state=CaseState.UNSOLVED if unsolved else CaseState.PROPOSED,
        proposal=proposal,
    )


def give_up(case: Case, why: str) -> Case:
    """End the case without an answer of the model."""
    return replace(_step(case, CaseState.WAITING), state=CaseState.UNSOLVED, note=why)


def resolve(case: Case) -> Case:
    return replace(_step(case, CaseState.WAITING), state=CaseState.RESOLVED)


def approve(case: Case, decision: Decision) -> Case:
    """Accept the proposal. If its cause posts nothing, the case ends here."""
    after = _step(case, CaseState.PROPOSED)
    if case.proposal is None:
        raise _refusal(case, "it has no proposal")
    state = CaseState.APPROVED if posts(case.proposal.cause) else CaseState.EXPLAINED
    return replace(after, state=state, decision=decision)


def finish(case: Case) -> Case:
    """Every payment is settled or skipped."""
    return replace(_step(case, CaseState.APPROVED), state=CaseState.SETTLED)


def reject(case: Case, decision: Decision) -> Case:
    return replace(_step(case, CaseState.PROPOSED), state=CaseState.REJECTED, decision=decision)


def retry(case: Case) -> Case:
    after = _step(case, CaseState.UNSOLVED, CaseState.REJECTED, CaseState.EXPLAINED)
    return replace(after, state=CaseState.RETRIED)


def _step(case: Case, *allowed: CaseState) -> Case:
    """The case one revision later, if it is in a state that allows the step."""
    if case.state not in allowed:
        raise _refusal(case, f"it would have to be {' or '.join(allowed)}")
    return replace(case, revision=case.revision + 1)


def _refusal(case: Case, problem: str) -> WrongState:
    return WrongState(f"case {case.number} is {case.state}: {problem}")
