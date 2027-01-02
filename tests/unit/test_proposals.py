from datetime import date
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.case_proposal import (
    MAX_QUOTES,
    CaseCause,
    CaseProposal,
    NoticeQuote,
    can_post,
    list_causes_for_subject,
    list_proposal_faults,
    read_proposal,
)
from domain.models.events import Notice
from domain.models.exception_group import CaseSubject, FeePattern, FeePatternPrice
from domain.models.fee_formula import FeeFormula
from domain.models.payment_match import ExceptionReason

DAY = date(2027, 1, 5)
TEXT = "Dear customer,\n\nFrom 1 January the fee for EUR is 3.1% + 0.30.\nNothing else changes."
NOTICE = Notice("N-12", date(2026, 12, 20), "New fee for EUR", TEXT)
READ = {"N-12": NOTICE}
QUOTE = NoticeQuote("N-12", "From 1 January the fee for EUR is 3.1% + 0.30.")

NAMED = FeePattern(FeeFormula(310, 30), FeeFormula(290, 30))
UNNAMED = FeePattern(None, None, (FeePatternPrice(400, 10_000, 340, 320),))


def subject(
    reason: ExceptionReason, *, fee: FeePattern | None = None, sale_found: bool = False
) -> CaseSubject:
    currency = "EUR" if reason is ExceptionReason.FEE_MISMATCH else None
    return CaseSubject("w5", DAY, reason, currency, fee, sale_found)


NEW_FEE = subject(ExceptionReason.FEE_MISMATCH, fee=NAMED)
FOUND_SALE = subject(ExceptionReason.GARBLED_REFERENCE, sale_found=True)


@pytest.mark.parametrize(
    ("of", "causes"),
    [
        pytest.param(NEW_FEE, {CaseCause.FEE_CHANGE, CaseCause.PROVIDER_ERROR}, id="fee-formula"),
        pytest.param(
            subject(ExceptionReason.FEE_MISMATCH, fee=UNNAMED),
            {CaseCause.FEE_CHANGE, CaseCause.PROVIDER_ERROR},
            id="several-fee-formulas",
        ),
        pytest.param(
            subject(ExceptionReason.FEE_MISMATCH), {CaseCause.PROVIDER_ERROR}, id="no-fee-formula"
        ),
        pytest.param(
            FOUND_SALE, {CaseCause.MISTYPED_REFERENCE, CaseCause.PROVIDER_ERROR}, id="sale-found"
        ),
        pytest.param(
            subject(ExceptionReason.GARBLED_REFERENCE),
            {CaseCause.PROVIDER_ERROR},
            id="no-sale-found",
        ),
        pytest.param(
            subject(ExceptionReason.AMOUNT_MISMATCH),
            {CaseCause.PROVIDER_ERROR, CaseCause.AMOUNT_WITHHELD},
            id="amount",
        ),
        pytest.param(
            subject(ExceptionReason.MISSING_IN_SETTLEMENT),
            {CaseCause.PAYOUT_DELAYED},
            id="not-paid",
        ),
        *(
            pytest.param(subject(reason), {CaseCause.PROVIDER_ERROR}, id=reason)
            for reason in (
                ExceptionReason.MISSING_IN_LEDGER,
                ExceptionReason.DUPLICATE_CAPTURE,
                ExceptionReason.DUPLICATE_ROW,
                ExceptionReason.CURRENCY_MISMATCH,
            )
        ),
    ],
)
def test_the_causes_that_a_case_can_have(of: CaseSubject, causes: set[CaseCause]) -> None:
    allowed = list_causes_for_subject(of)

    assert set(allowed) == causes | {CaseCause.UNEXPLAINED}
    assert len(allowed) == len(set(allowed))
    for cause in CaseCause:
        faults = list_proposal_faults(CaseProposal(cause, (QUOTE,)), of, READ)
        assert (faults == ()) == (cause in allowed)


def test_only_two_causes_post_something() -> None:
    assert {cause for cause in CaseCause if can_post(cause)} == {
        CaseCause.FEE_CHANGE,
        CaseCause.MISTYPED_REFERENCE,
    }


@pytest.mark.parametrize(
    ("cause", "of", "needs_notice"),
    [
        (CaseCause.FEE_CHANGE, NEW_FEE, True),
        (CaseCause.MISTYPED_REFERENCE, FOUND_SALE, False),
        (CaseCause.PROVIDER_ERROR, NEW_FEE, True),
        (CaseCause.PAYOUT_DELAYED, subject(ExceptionReason.MISSING_IN_SETTLEMENT), True),
        (CaseCause.AMOUNT_WITHHELD, subject(ExceptionReason.AMOUNT_MISMATCH), True),
        (CaseCause.UNEXPLAINED, NEW_FEE, False),
    ],
)
def test_a_cause_that_the_provider_has_to_tell_needs_a_notice(
    cause: CaseCause, of: CaseSubject, needs_notice: bool
) -> None:
    faults = list_proposal_faults(CaseProposal(cause, ()), of, READ)

    assert faults == ((f"{cause} needs a quote from a notice",) if needs_notice else ())


@pytest.mark.parametrize(
    ("quote", "passes"),
    [
        pytest.param("From 1 January the fee for EUR is 3.1% + 0.30.", True, id="word-for-word"),
        pytest.param(
            "From 1 January\n  the fee for EUR is 3.1% + 0.30.", True, id="other-line-breaks"
        ),
        pytest.param("  the fee for EUR is 3.1% + 0.30.\r\n", True, id="spaces-around-it"),
        pytest.param("customer, From 1 January", True, id="across-an-empty-line"),
        pytest.param("From 1 January the fee for EUR is 3.2% + 0.30.", False, id="altered"),
        pytest.param("from 1 january the fee for EUR is 3.1% + 0.30.", False, id="other-case"),
        pytest.param("From 1January the fee for EUR", False, id="space-left-out"),
        pytest.param("the fee for EUR is 3.1 % + 0.30.", False, id="space-put-in"),
        pytest.param("the fee for EUR is 3.1% \u2013 0.30", False, id="other-sign"),
        pytest.param("the fee for EUR ... 0.30.", False, id="words-left-out"),
        pytest.param("New fee for EUR", False, id="from-the-subject"),
        pytest.param("for EUR is", True, id="10-characters"),
        pytest.param("is 3.1% +", False, id="9-characters"),
        pytest.param("  is   3.1%   +  ", False, id="9-characters-and-spaces"),
        pytest.param("3.1% + 0.", False, id="9-characters-and-cut"),
        pytest.param("", False, id="empty"),
    ],
)
def test_a_quote_is_in_its_notice_word_for_word(quote: str, passes: bool) -> None:
    faults = list_proposal_faults(
        CaseProposal(CaseCause.FEE_CHANGE, (NoticeQuote("N-12", quote),)), NEW_FEE, READ
    )

    assert (faults == ()) == passes


FEE = "The fee is now 3.1% + 0.30."


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        pytest.param(FEE, "1% + 0.30.", id="begins-after-a-point"),
        pytest.param(FEE, ".1% + 0.30.", id="begins-with-a-point"),
        pytest.param(FEE, "is now 3.1% + 0", id="ends-before-a-point"),
        pytest.param(FEE, "is now 3.1% + 0.", id="ends-with-a-point"),
        pytest.param(FEE, "is now 3.1% + 0.3", id="ends-inside-the-decimals"),
        pytest.param("The fee is now 13.1% + 0.30.", "3.1% + 0.30.", id="begins-inside-a-number"),
        pytest.param(
            "The fee for EUR is 3.1% + 0.305.",
            "fee for EUR is 3.1% + 0.30",
            id="leaves-a-digit-out",
        ),
        pytest.param(
            "The fee is unchanged at 2.9%.", "changed at 2.9%.", id="begins-inside-a-word"
        ),
        pytest.param("The fee is unchanged at 2.9%.", "The fee is un", id="ends-inside-a-word"),
        pytest.param("We keep 1,360.00 for now.", "360.00 for now.", id="begins-after-a-comma"),
        pytest.param("For now we keep 1,360.00.", "For now we keep 1", id="ends-before-a-comma"),
        pytest.param("The fee is .5% from now on.", "5% from now on.", id="leaves-a-point-out"),
        pytest.param("The fee can't change.", "The fee can", id="ends-before-an-apostrophe"),
        pytest.param(
            "We keep 1\u2019360.00 from now on.",
            "360.00 from now on.",
            id="begins-after-an-apostrophe",
        ),
        pytest.param("Die Gebu\u0308hr ist neu.", "hr ist neu.", id="begins-after-an-accent"),
        pytest.param(
            "Ab jetzt neue Gebu\u0308hr.", "Ab jetzt neue Gebu", id="leaves-an-accent-out"
        ),
        pytest.param("\u624b\u6570\u6599" * 9, "\u624b\u6570\u6599" * 4, id="no-spaces"),
    ],
)
def test_a_quote_is_not_cut_inside_a_word_or_a_number(text: str, quote: str) -> None:
    read = {"N-1": Notice("N-1", DAY, "Fee", text)}

    faults = list_proposal_faults(
        CaseProposal(CaseCause.FEE_CHANGE, (NoticeQuote("N-1", quote),)), NEW_FEE, read
    )

    assert quote in text
    assert faults == (
        "quote 1 begins or ends inside a word or a number of notice 'N-1'. Quote all of it",
    )


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        pytest.param(FEE, FEE, id="all-of-it"),
        pytest.param(FEE, "is now 3.1% + 0.30", id="without-the-last-point"),
        pytest.param("The fee(new) is 3.1%.", "(new) is 3.1%", id="begins-with-a-sign"),
        pytest.param("All of it: fee(new)now.", "of it: fee(new)", id="ends-with-a-sign"),
        pytest.param("In version 2, 3.1% is new.", "3.1% is new.", id="after-a-comma-and-a-space"),
        pytest.param(
            "The fee is .5% from now on.", ".5% from now on.", id="with-its-leading-point"
        ),
        pytest.param("The 'new fee' is 3.1%.", "new fee' is 3.1%", id="inside-quotation-marks"),
        pytest.param("xab ab ab ab ab", "ab ab ab ab", id="in-a-place-that-overlaps-another"),
        pytest.param(
            "As of Jan.2027 it is 3.1%.", "2027 it is 3.1%", id="after-a-word-and-a-point"
        ),
        pytest.param("It was 13.1% + 0.30. It is 3.1% + 0.30.", "3.1% + 0.30.", id="second-place"),
        pytest.param(
            "\u65e7\u6599\u91d1\u3002\u624b\u6570\u6599\u306f3.1%\u306b\u306a\u308a\u307e\u3059\u3002",
            "\u624b\u6570\u6599\u306f3.1%\u306b\u306a\u308a\u307e\u3059",
            id="a-sentence-without-spaces",
        ),
    ],
)
def test_a_quote_that_is_whole_in_one_place_passes(text: str, quote: str) -> None:
    read = {"N-1": Notice("N-1", DAY, "Fee", text)}

    assert (
        list_proposal_faults(
            CaseProposal(CaseCause.FEE_CHANGE, (NoticeQuote("N-1", quote),)), NEW_FEE, read
        )
        == ()
    )


@pytest.mark.parametrize(
    ("text", "passes"),
    [
        pytest.param("\u00fc" * 300, True, id="300"),  # 600 bytes
        pytest.param("\u00fc" * 301, False, id="301"),
        pytest.param("x" * 149 + "  \n  " + "x" * 150, True, id="300-with-one-space"),
    ],
)
def test_a_quote_has_300_characters_at_most(text: str, passes: bool) -> None:
    read = {"N-1": Notice("N-1", DAY, "Long", text)}

    faults = list_proposal_faults(
        CaseProposal(CaseCause.FEE_CHANGE, (NoticeQuote("N-1", text),)), NEW_FEE, read
    )

    assert faults == (() if passes else ("quote 1 has 301 characters, and 10 to 300 are allowed",))


def test_a_notice_counts_only_if_it_was_read() -> None:
    proposal = CaseProposal(CaseCause.FEE_CHANGE, (QUOTE,))

    assert list_proposal_faults(proposal, NEW_FEE, {}) == (
        "quote 1 is from notice 'N-12', which was not read in this case",
    )
    assert list_proposal_faults(proposal, NEW_FEE, {"N-1": Notice("N-1", DAY, "Other", TEXT)}) != ()


def test_a_cause_without_a_notice_still_has_to_quote_correctly() -> None:
    wrong = NoticeQuote("N-12", "the fee for EUR is 3.2% + 0.30.")

    for cause, of in ((CaseCause.UNEXPLAINED, NEW_FEE), (CaseCause.MISTYPED_REFERENCE, FOUND_SALE)):
        assert list_proposal_faults(CaseProposal(cause, (QUOTE,)), of, READ) == ()
        assert list_proposal_faults(CaseProposal(cause, (wrong,)), of, READ) != ()


def test_every_fault_is_named_at_once() -> None:
    quotes = (QUOTE, NoticeQuote("N-12", "3.2%"), NoticeQuote("N-99", QUOTE.text))

    assert list_proposal_faults(CaseProposal(CaseCause.PAYOUT_DELAYED, quotes), NEW_FEE, READ) == (
        "payout_delayed is not possible for this case, only fee_change, provider_error, "
        "unexplained",
        "quote 2 has 4 characters, and 10 to 300 are allowed",
        "quote 2 is not in the text of notice 'N-12' word for word",
        "quote 3 is from notice 'N-99', which was not read in this case",
    )


def test_a_fault_repeats_no_content_and_can_be_shown_and_stored() -> None:
    # The model may put anything into the ID, such as a notice, or what hides a line in a terminal.
    ids = [TEXT * 100, "\x1b[2K", "\ud800", "\u202e"]
    quotes = tuple(NoticeQuote(notice_id, TEXT * 10) for notice_id in ids)

    faults = list_proposal_faults(CaseProposal(CaseCause.FEE_CHANGE, quotes), NEW_FEE, READ)

    assert len(faults) == 8
    for fault in faults:
        assert len(fault) < 120
        assert fault.isprintable()
        fault.encode()


def quoted(**changes: Any) -> dict[str, Any]:
    return {"notice_id": "N-12", "text": QUOTE.text} | changes


def test_a_proposal_is_read() -> None:
    assert read_proposal({"cause": "fee_change", "evidence": [quoted()]}) == CaseProposal(
        CaseCause.FEE_CHANGE, (QUOTE,)
    )
    assert read_proposal({"evidence": [], "cause": "unexplained"}) == CaseProposal(
        CaseCause.UNEXPLAINED, ()
    )


def test_a_quote_is_kept_on_one_line() -> None:
    text = " From 1 January\n  the fee for EUR\tis 3.1% + 0.30.\n"

    proposal = read_proposal({"cause": "fee_change", "evidence": [quoted(text=text)]})

    assert proposal == CaseProposal(CaseCause.FEE_CHANGE, (QUOTE,))


def nested(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        pytest.param(None, "the proposal must be an object with cause and evidence", id="null"),
        pytest.param([quoted()], "the proposal must be an object", id="list"),
        pytest.param("unexplained", "the proposal must be an object", id="string"),
        pytest.param({}, "the proposal has no cause", id="empty"),
        pytest.param({"cause": "unexplained"}, "the proposal has no evidence", id="no-evidence"),
        pytest.param(
            {"cause": "unexplained", "evidence": [], "amount": 8000},
            "the proposal has an unknown field 'amount'",
            id="amount",
        ),
        pytest.param(
            {"cause": "unexplained", "evidence": [], "x" * 10_000: 1},
            "the proposal has an unknown field 'xxx",
            id="long-field",
        ),
        pytest.param({"cause": "Fee_Change", "evidence": []}, "not 'Fee_Change'", id="other-case"),
        pytest.param({"cause": "fee change", "evidence": []}, "not 'fee change'", id="spelling"),
        pytest.param({"cause": "x" * 10_000, "evidence": []}, "cause must be one of", id="long"),
        pytest.param({"cause": "\ud800", "evidence": []}, "cause must be one of", id="surrogate"),
        pytest.param({"cause": None, "evidence": []}, "cause must be a string", id="null-cause"),
        pytest.param({"cause": 1, "evidence": []}, "cause must be a string", id="number"),
        pytest.param(
            {"cause": ["fee_change"], "evidence": []}, "cause must be a string", id="list-cause"
        ),
        pytest.param(
            {"cause": nested(100_000), "evidence": []}, "cause must be a string", id="deep-cause"
        ),
        pytest.param({"cause": "fee_change", "evidence": None}, "evidence must be a list", id="no"),
        pytest.param(
            {"cause": "fee_change", "evidence": quoted()}, "evidence must be a list", id="object"
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": "N-12"}, "evidence must be a list", id="text"
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": ["N-12"]},
            "quote 1 must be an object with notice_id and text",
            id="id-alone",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted(), nested(100_000)]},
            "quote 2 must be an object",
            id="deep-evidence",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted(), {"notice_id": "N-12"}]},
            "quote 2 has no text",
            id="no-text",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [{"text": QUOTE.text}]},
            "quote 1 has no notice_id",
            id="no-id",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted(amount=1)]},
            "quote 1 has an unknown field 'amount'",
            id="amount-in-evidence",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted(notice_id=12)]},
            "the notice_id of quote 1 must be a string",
            id="number-as-id",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted(text=[QUOTE.text])]},
            "the text of quote 1 must be a string",
            id="list-as-text",
        ),
        pytest.param(
            {"cause": "fee_change", "evidence": [quoted()] * 100_000},
            f"evidence has 100000 quotes, and {MAX_QUOTES} are allowed",
            id="many-quotes",
        ),
    ],
)
def test_anything_else_is_refused_with_its_reason(value: object, problem: str) -> None:
    with pytest.raises(ValueError, match=problem) as refused:
        read_proposal(value)

    assert len(str(refused.value)) < 200
    str(refused.value).encode()


def test_as_many_quotes_as_allowed_are_read() -> None:
    value = {"cause": "fee_change", "evidence": [quoted()] * MAX_QUOTES}

    assert read_proposal(value).evidence == (QUOTE,) * MAX_QUOTES


_any_text = st.text(st.characters(codec=None), max_size=20)  # lone surrogates too, as in JSON
_any_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | _any_text,
    lambda values: st.lists(values, max_size=4) | st.dictionaries(_any_text, values, max_size=4),
    max_leaves=8,
)


def _object(**fields: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, Any]]:
    """Mostly an object with these fields, as random ones almost never have their names."""
    return st.fixed_dictionaries({}, optional={**fields, "amount": _any_json}) | (
        st.fixed_dictionaries(fields)
    )


_quotes = _object(
    notice_id=st.just("N-12") | _any_json, text=st.sampled_from([QUOTE.text, TEXT]) | _any_json
)
_proposals = _object(
    cause=st.sampled_from(CaseCause).map(str) | _any_json,
    evidence=st.lists(_quotes | _any_json, max_size=3) | _any_json,
)


@given(_proposals | _any_json)
def test_whatever_a_model_writes_gives_a_proposal_or_a_reason(value: object) -> None:
    try:
        proposal = read_proposal(value)
    except ValueError as refused:
        texts: tuple[str, ...] = (str(refused),)
    else:
        assert isinstance(value, dict)
        assert value.keys() == {"cause", "evidence"}
        texts = list_proposal_faults(proposal, NEW_FEE, READ)
    for text in texts:
        assert 0 < len(text) < 200
        assert text.isprintable()
        text.encode()
