"""What a model may propose as the cause of a case, and how that is checked."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from domain.models.events import Notice
from domain.models.grouping import Subject
from domain.models.matching import ReasonCode

MIN_QUOTE_LENGTH = 10
MAX_QUOTE_LENGTH = 300

# A person reads every quote, and the model gets an answer to each that is wrong. Far more than a
# cause needs.
MAX_QUOTES = 20

_MAX_SHOWN = 40  # characters of a text that the model made up

# What belongs to a word or a number besides letters and digits: an accent that is a character of
# its own, a point or a comma before a digit unless a letter stands before it, as in ".5%" but not
# in "Jan.2027", and an apostrophe between two letters or digits, as in "can't" and "1'360.00".
_WORD_OR_NUMBER = re.compile(
    r"(?:[^\W_]|[\u0300-\u036f]|(?<![^\W\d_])[.,](?=\d)|(?<=[^\W_])['\u2019](?=[^\W_]))+"
)


class Cause(StrEnum):
    FEE_CHANGE = "fee_change"
    MISTYPED_REFERENCE = "mistyped_reference"
    PROVIDER_ERROR = "provider_error"
    PAYOUT_DELAYED = "payout_delayed"
    AMOUNT_WITHHELD = "amount_withheld"
    UNEXPLAINED = "unexplained"


_POSTING = frozenset({Cause.FEE_CHANGE, Cause.MISTYPED_REFERENCE})
_WITHOUT_NOTICE = frozenset({Cause.MISTYPED_REFERENCE, Cause.UNEXPLAINED})


@dataclass(frozen=True, slots=True)
class Quote:
    notice_id: str
    text: str


@dataclass(frozen=True, slots=True)
class Proposal:
    cause: Cause
    evidence: tuple[Quote, ...]


def posts(cause: Cause) -> bool:
    """Whether an approval settles payments. For any other cause it is stored and posts nothing."""
    return cause in _POSTING


def causes_for(subject: Subject) -> tuple[Cause, ...]:
    """The causes that a case about this can have. `unexplained` is always one of them."""
    reason = subject.reason
    possible = {
        Cause.FEE_CHANGE: reason is ReasonCode.FEE_MISMATCH and subject.fee is not None,
        Cause.MISTYPED_REFERENCE: reason is ReasonCode.GARBLED_REFERENCE and subject.sale_found,
        Cause.PROVIDER_ERROR: reason is not ReasonCode.MISSING_IN_SETTLEMENT,
        Cause.PAYOUT_DELAYED: reason is ReasonCode.MISSING_IN_SETTLEMENT,
        Cause.AMOUNT_WITHHELD: reason is ReasonCode.AMOUNT_MISMATCH,
        Cause.UNEXPLAINED: True,
    }
    return tuple(cause for cause, is_possible in possible.items() if is_possible)


def read_proposal(value: object) -> Proposal:
    """Read what a model wrote, which can be any JSON value.

    Only `{"cause": ..., "evidence": [{"notice_id": ..., "text": ...}]}` is a proposal. Raises
    ValueError for anything else, with a text for the model that says what is wrong. Each quote is
    kept on one line, with single spaces.
    """
    fields = _fields_of(value, "the proposal", "cause", "evidence")
    cause = _text_of(fields, "cause", "cause")
    if cause not in set(Cause):
        raise ValueError(f"cause must be one of {', '.join(Cause)}, not {_shown(cause)}")
    evidence = fields["evidence"]
    if not isinstance(evidence, list):
        raise ValueError("evidence must be a list")
    if len(evidence) > MAX_QUOTES:
        raise ValueError(f"evidence has {len(evidence)} quotes, and {MAX_QUOTES} are allowed")
    return Proposal(
        Cause(cause), tuple(_read_quote(quote, f"quote {n}") for n, quote in enumerate(evidence, 1))
    )


def faults_of(proposal: Proposal, subject: Subject, read: Mapping[str, Notice]) -> tuple[str, ...]:
    """Say in words for the model what is wrong with a proposal. Empty if it passes.

    `read` holds the notices that the agent has read in this case, by ID. No fault repeats what a
    notice or a quote says.
    """
    cause = proposal.cause
    possible = causes_for(subject)
    faults = []
    if cause not in possible:
        faults.append(f"{cause} is not possible for this case, only {', '.join(possible)}")
    if not proposal.evidence and cause not in _WITHOUT_NOTICE:
        faults.append(f"{cause} needs a quote from a notice")
    for number, quote in enumerate(proposal.evidence, 1):
        text = _on_one_line(quote.text)
        if not MIN_QUOTE_LENGTH <= len(text) <= MAX_QUOTE_LENGTH:
            faults.append(
                f"quote {number} has {len(text)} characters, "
                f"and {MIN_QUOTE_LENGTH} to {MAX_QUOTE_LENGTH} are allowed"
            )
        notice = read.get(quote.notice_id)
        source = f"notice {_shown(quote.notice_id)}"
        if notice is None:
            faults.append(f"quote {number} is from {source}, which was not read in this case")
            continue
        whole = _on_one_line(notice.text)
        if text not in whole:
            faults.append(f"quote {number} is not in the text of {source} word for word")
        elif _is_cut(text, whole):
            faults.append(
                f"quote {number} begins or ends inside a word or a number of {source}. "
                "Quote all of it"
            )
    return tuple(faults)


def _is_cut(quote: str, text: str) -> bool:
    """Whether the quote begins or ends inside a word or a number, wherever it is in the text.

    Cut out of "13.1%", a quote could say "3.1%".
    """
    inside = {
        place
        for found in _WORD_OR_NUMBER.finditer(text)
        for place in range(found.start() + 1, found.end())
    }
    start = text.find(quote)
    while start >= 0:
        if inside.isdisjoint((start, start + len(quote))):
            return False
        start = text.find(quote, start + 1)
    return True


def _read_quote(value: object, name: str) -> Quote:
    fields = _fields_of(value, name, "notice_id", "text")
    notice_id = _text_of(fields, "notice_id", f"the notice_id of {name}")
    return Quote(notice_id, _on_one_line(_text_of(fields, "text", f"the text of {name}")))


def _fields_of(value: object, name: str, *expected: str) -> dict[str, object]:
    """The fields of an object that has exactly the expected ones."""
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object with {' and '.join(expected)}")
    for field in expected:
        if field not in value:
            raise ValueError(f"{name} has no {field}")
    for field in value:
        if field not in expected:
            raise ValueError(f"{name} has an unknown field {_shown(str(field))}")
    return value


def _text_of(fields: Mapping[str, object], field: str, name: str) -> str:
    value = fields[field]
    if not isinstance(value, str):
        # Without the value, which can be of any size.
        raise ValueError(f"{name} must be a string")
    return value


def _on_one_line(text: str) -> str:
    """Every run of spaces and line breaks becomes one space, and none is left at the ends."""
    return " ".join(text.split())


def _shown(text: str) -> str:
    """In quotation marks, cut, and with an escape for each character that cannot be printed."""
    return repr(text if len(text) <= _MAX_SHOWN else f"{text[:_MAX_SHOWN]}...")
