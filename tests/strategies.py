"""Hypothesis strategies for the events of one window."""

from hypothesis import strategies as st

from domain.events import Event, PaymentCaptured, SettlementRow, WindowClosed
from domain.refs import make_ref
from tests.fakes import WINDOW_DATE

type _Payment = tuple[str, int, str, int]

# Few values, so that mismatches and repeated references are common.
_REFS = st.sampled_from([make_ref(number) for number in range(1, 6)])
_TERMS = (st.sampled_from([1000, 2000]), st.sampled_from(["USD", "EUR"]), st.sampled_from([30, 60]))
_PAYMENTS = st.tuples(_REFS, *_TERMS)
_NOISE: st.SearchStrategy[list[_Payment]] = st.one_of(
    st.just([]), st.just([]), st.lists(_PAYMENTS, max_size=3)
)


def _claims(payment: _Payment) -> st.SearchStrategy[_Payment]:
    """Mostly the correct claim about a payment, sometimes one with other terms."""
    correct = st.just(payment)
    return st.one_of(correct, correct, correct, st.tuples(st.just(payment[0]), *_TERMS))


@st.composite
def deliveries(draw: st.DrawFn) -> tuple[list[Event], list[Event]]:
    """The events of one window in sorted order, and a reordering with repeats.

    Rows drawn on their own almost never match, so most are derived from a capture.
    """
    captures = draw(st.lists(_PAYMENTS, max_size=5, unique_by=lambda payment: payment[0]))
    captures += draw(_NOISE)
    rows = [
        draw(_claims(payment))
        for payment in captures
        for _ in range(draw(st.sampled_from([1, 1, 1, 0, 2])))
    ]
    rows += draw(_NOISE)
    events: list[Event] = [
        *(PaymentCaptured(f"c{i}", "w1", *fields) for i, fields in enumerate(captures)),
        *(
            SettlementRow(f"r{i}", "w1", ref, gross, fee, gross - fee, currency)
            for i, (ref, gross, currency, fee) in enumerate(rows)
        ),
        WindowClosed("close", "w1", len(captures), len(rows), WINDOW_DATE),
    ]
    repeats = draw(st.lists(st.sampled_from(events), max_size=8))
    return events, draw(st.permutations(events + repeats))
