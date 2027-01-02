"""Groups the exceptions of one window that look alike. Each group becomes a case."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import chain
from typing import NamedTuple

from domain.models.events import PaymentCapturedEvent, SettlementRow
from domain.models.fee_formula import FeeCharge, FeeFormula, find_fit
from domain.models.payment_match import ExceptionReason, ReconciliationException, find_mismatch

# For each currency of a window, so that all cases of a window fit one transaction. Far more than
# the fees that a provider charges at one time.
MAX_FORMULAS = 10

# A row may name any three capital letters, so one bad file could make a case too large to store.
MAX_CURRENCIES = 100

_MAX_PRICES = 10  # as many as a person takes in at a glance


@dataclass(frozen=True, slots=True)
class FeePatternPrice:
    """How many sales have the same amount and the same two fees. The amounts are for one sale."""

    sales: int
    amount_minor: int
    charged_minor: int
    expected_minor: int


@dataclass(frozen=True, slots=True)
class FeePattern:
    """What the fees of a group have in common."""

    charged: FeeFormula | None  # None if several formulas explain nearly the same fees
    expected: FeeFormula | None  # None if none, or more than one, explains all that we expected
    prices: tuple[FeePatternPrice, ...] = ()  # the ten most frequent, if `charged` is None


@dataclass(frozen=True, slots=True)
class CaseSubject:
    """What the exceptions of a case have in common."""

    window_id: str
    window_date: date
    reason: ExceptionReason
    currency: str | None = None  # only for a fee_mismatch
    fee: FeePattern | None = None  # None too if an approval could not settle the payments
    sale_found: bool = False  # only for a garbled_reference


@dataclass(frozen=True, slots=True)
class CaseTotals:
    """What the payments of a case add up to in one currency.

    `sold_minor` and `expected_minor` are the amounts and the fees in our books, from the captures.
    `claimed_minor` and `charged_minor` are the gross amounts and the fees of the provider, from
    the rows. Each adds up in the currency that the capture or the row itself names. What is
    missing adds nothing, and a capture or a row that several exceptions name adds up once.

    `payments` counts the exceptions whose capture or row names the currency. One that names two
    currencies counts in both, as each has a part of its money.
    """

    currency: str
    payments: int
    sold_minor: int
    claimed_minor: int
    charged_minor: int
    expected_minor: int


@dataclass(frozen=True, slots=True)
class CaseMember:
    exception_id: str
    payment_ref: str | None = None  # of the payment that was found for a garbled reference


@dataclass(frozen=True, slots=True)
class ExceptionFinding:
    """An exception with what is known of its payment."""

    # As it is stored. An exception with many pieces of evidence is read without some of them, and
    # `exception.exception_id` is then another one.
    exception_id: str
    exception: ReconciliationException
    capture: PaymentCapturedEvent | None
    row: SettlementRow | None
    settled: bool = False  # whether the sale is settled by now
    payment_ref: str | None = None  # of the payment that was found for a garbled reference


@dataclass(frozen=True, slots=True)
class ExceptionGroup:
    subject: CaseSubject
    totals: tuple[CaseTotals, ...]  # most payments first, of 100 currencies at most
    members: tuple[CaseMember, ...]  # all of them, by exception ID


class _Terms(NamedTuple):
    """The amount of a sale, with the fee on its row and with the one in our books."""

    charged: FeeCharge
    expected: FeeCharge


def group_exceptions(
    window_id: str,
    window_date: date,
    findings: Iterable[ExceptionFinding],
    known: Mapping[str, Sequence[FeePattern]],
) -> list[ExceptionGroup]:
    """Put each finding into exactly one group. Their order changes nothing.

    `known` holds the patterns with a formula that the window has already, by currency. They are
    tried first, in their order.
    """
    alike: defaultdict[CaseSubject, list[ExceptionFinding]] = defaultdict(list)
    fees: defaultdict[str | None, list[ExceptionFinding]] = defaultdict(list)
    for finding in findings:
        reason = finding.exception.reason
        if finding.exception.window_id != window_id:
            raise ValueError(f"{finding.exception_id} is not from window {window_id}")
        if reason is ExceptionReason.FEE_MISMATCH:
            # Capture and row have the same currency, or the reason would be another one.
            event = finding.capture or finding.row
            fees[event.currency if event else None].append(finding)
        else:
            is_garbled = reason is ExceptionReason.GARBLED_REFERENCE
            sale_found = is_garbled and _sale_to_settle(finding) is not None
            alike[CaseSubject(window_id, window_date, reason, sale_found=sale_found)].append(
                finding
            )

    for currency, of_currency in fees.items():
        patterns = known.get(currency, ()) if currency else ()
        for fee, same_fee in _by_fee(of_currency, patterns).items():
            subject = CaseSubject(
                window_id, window_date, ExceptionReason.FEE_MISMATCH, currency, fee
            )
            alike[subject] = same_fee

    groups = [
        ExceptionGroup(
            subject,
            _add_up(members),
            tuple(
                sorted(
                    (
                        CaseMember(finding.exception_id, _sale_to_settle(finding))
                        for finding in members
                    ),
                    key=lambda member: member.exception_id,
                )
            ),
        )
        for subject, members in alike.items()
    ]
    return sorted(groups, key=_place)


def _sale_to_settle(finding: ExceptionFinding) -> str | None:
    """None too if the sale is settled by now, as an approval would skip it then."""
    return None if finding.settled else finding.payment_ref


def _by_fee(
    findings: Iterable[ExceptionFinding], known: Sequence[FeePattern]
) -> dict[FeePattern | None, list[ExceptionFinding]]:
    """Divide the fee mismatches of one currency by their pattern, or None if they have none."""
    groups: defaultdict[FeePattern | None, list[ExceptionFinding]] = defaultdict(list)
    by_terms: defaultdict[_Terms, list[ExceptionFinding]] = defaultdict(list)
    for finding in findings:
        terms = _terms_to_settle(finding)
        if terms is None:
            groups[None].append(finding)
        else:
            by_terms[terms].append(finding)

    patterns = _find_patterns({terms: len(same) for terms, same in by_terms.items()}, known)
    for terms, same in by_terms.items():
        groups[patterns.get(terms)].extend(same)
    return groups


def _terms_to_settle(finding: ExceptionFinding) -> _Terms | None:
    """None if an approval could not settle the payment with the fee on its row.

    With a pattern it would be skipped then, and the next run would put it into the same case.
    """
    capture, row = finding.capture, finding.row
    if finding.settled or capture is None or row is None:
        return None
    if find_mismatch(capture, row) is not ExceptionReason.FEE_MISMATCH:
        return None  # more than the fee is wrong
    if not 0 <= row.fee_minor <= row.gross_minor:
        return None
    return _Terms(
        FeeCharge(row.gross_minor, row.fee_minor),
        FeeCharge(capture.amount_minor, capture.expected_fee_minor),
    )


def _find_patterns(
    sales: Mapping[_Terms, int], known: Sequence[FeePattern]
) -> dict[_Terms, FeePattern]:
    """Find the pattern of each of the terms. Those that fit none are not in the result.

    `sales` holds how many sales have the same terms.
    """
    named: dict[FeeFormula, FeePattern] = {}
    for pattern in known:
        if pattern.charged is not None:
            named.setdefault(pattern.charged, pattern)  # several cases can have the same formula

    found: dict[_Terms, FeePattern] = {}
    for terms in sales:
        for formula, pattern in named.items():
            if formula.calculate_fee(terms.charged.amount_minor) == terms.charged.fee_minor:
                found[terms] = pattern
                break

    left = {terms: count for terms, count in sales.items() if terms not in found}
    for _ in range(MAX_FORMULAS - len(named)):
        fit = find_fit(_count((terms.charged, count) for terms, count in left.items()))
        if fit is None:
            break
        explained = {terms: count for terms, count in left.items() if terms.charged in fit.charges}
        found |= dict.fromkeys(explained, _describe(fit.formula, explained))
        left = {terms: count for terms, count in left.items() if terms not in explained}
    return found


def _describe(charged: FeeFormula | None, sales: Mapping[_Terms, int]) -> FeePattern:
    expected = _count((terms.expected, count) for terms, count in sales.items())
    fit = find_fit(expected)
    return FeePattern(
        charged,
        # A formula for only some of them would be a wrong thing to compare with.
        expected=fit.formula if fit and len(fit.charges) == len(expected) else None,
        prices=() if charged else _most_frequent(sales),
    )


def _most_frequent(sales: Mapping[_Terms, int]) -> tuple[FeePatternPrice, ...]:
    """With equal counts the lower amount comes first, then the lower fees."""
    ranked = sorted(sales.items(), key=lambda item: (-item[1], item[0]))
    return tuple(
        FeePatternPrice(count, charged.amount_minor, charged.fee_minor, expected.fee_minor)
        for (charged, expected), count in ranked[:_MAX_PRICES]
    )


def _count(sales: Iterable[tuple[FeeCharge, int]]) -> Counter[FeeCharge]:
    counts: Counter[FeeCharge] = Counter()
    for charge, count in sales:
        counts[charge] += count
    return counts


def _add_up(findings: Sequence[ExceptionFinding]) -> tuple[CaseTotals, ...]:
    # By evidence, as several exceptions can name the same one.
    captures = {f.capture.evidence: f.capture for f in findings if f.capture}
    rows = {f.row.evidence: f.row for f in findings if f.row}

    sold: Counter[str] = Counter()
    expected: Counter[str] = Counter()
    for capture in captures.values():
        sold[capture.currency] += capture.amount_minor
        expected[capture.currency] += capture.expected_fee_minor
    claimed: Counter[str] = Counter()
    charged: Counter[str] = Counter()
    for row in rows.values():
        claimed[row.currency] += row.gross_minor
        charged[row.currency] += row.fee_minor

    payments = Counter(
        chain.from_iterable(
            {event.currency for event in (f.capture, f.row) if event} for f in findings
        )
    )
    most = sorted(payments, key=lambda currency: (-payments[currency], currency))[:MAX_CURRENCIES]
    return tuple(
        CaseTotals(
            currency,
            payments[currency],
            sold_minor=sold[currency],
            claimed_minor=claimed[currency],
            charged_minor=charged[currency],
            expected_minor=expected[currency],
        )
        for currency in most
    )


def _place(group: ExceptionGroup) -> tuple[str, str, bool, bool, bool, FeeFormula, str]:
    """By reason, currency and formula. Groups with a sale, a pattern or a formula come first.

    If all of that is equal, the lowest exception ID decides.
    """
    subject = group.subject
    formula = subject.fee.charged if subject.fee else None
    return (
        subject.reason,
        subject.currency or "",
        not subject.sale_found,
        subject.fee is None,
        formula is None,
        formula or FeeFormula(0, 0),
        group.members[0].exception_id,
    )
