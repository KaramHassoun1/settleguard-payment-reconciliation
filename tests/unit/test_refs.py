import string

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.payment_ref import is_valid_ref, list_similar_refs, make_ref

# Where a reference has a digit, and where the next character is one too.
DIGITS = [*range(4, 14), 15, 16]
NEIGHBOURS = [*range(4, 13), 15]


def test_ref_round_trip() -> None:
    ref = make_ref(42)
    assert ref.startswith("PAY-0000000042-")
    assert len(ref) == 17
    assert is_valid_ref(ref)


def test_check_digits_are_mod_97_and_zero_padded() -> None:
    # 100 % 97 = 3 and 3000 % 97 = 90
    assert make_ref(1) == "PAY-0000000001-95"
    assert make_ref(30) == "PAY-0000000030-08"


@given(st.integers(0, 9_999_999_999), st.integers(4, 13), st.integers(1, 9))
def test_any_single_digit_change_is_detected(number: int, pos: int, delta: int) -> None:
    ref = make_ref(number)
    changed = str((int(ref[pos]) + delta) % 10)
    assert not is_valid_ref(ref[:pos] + changed + ref[pos + 1 :])


@given(st.integers(0, 9_999_999_999), st.sampled_from([15, 16]), st.integers(1, 9))
def test_any_check_digit_change_is_detected(number: int, pos: int, delta: int) -> None:
    ref = make_ref(number)
    changed = str((int(ref[pos]) + delta) % 10)
    assert not is_valid_ref(ref[:pos] + changed + ref[pos + 1 :])


@pytest.mark.parametrize(
    ("number", "check", "alias"),
    [(65, "97", "00"), (97, "98", "01"), (32, "02", "99")],
)
def test_check_digits_congruent_to_the_canonical_ones_are_invalid(
    number: int, check: str, alias: str
) -> None:
    ref = make_ref(number)
    assert ref.endswith(check)
    assert is_valid_ref(ref)
    assert not is_valid_ref(ref[:-2] + alias)


@pytest.mark.parametrize("number", [-1, 10_000_000_000])
def test_number_must_fit_ten_digits(number: int) -> None:
    with pytest.raises(ValueError):
        make_ref(number)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "PAY-0000000001",
        "PAY-000000001-95",
        "pay-0000000001-95",
        " PAY-0000000001-95",
        "PAY-0000000001-95\n",
        "PAY-000000000\u0661-95",  # non-ASCII digit one
    ],
)
def test_only_the_exact_pattern_is_valid(bad: str) -> None:
    assert not is_valid_ref(bad)


def garblings(text: str) -> set[str]:
    """Every other text with one digit changed, or with two neighbouring digits swapped."""
    changed = {text[:i] + digit + text[i + 1 :] for i in DIGITS for digit in string.digits}
    swapped = {text[:i] + text[i + 1] + text[i] + text[i + 2 :] for i in NEIGHBOURS}
    return (changed | swapped) - {text}


@given(st.integers(0, 9_999_999_999))
def test_the_original_is_similar_to_each_of_its_garblings(number: int) -> None:
    ref = make_ref(number)
    assert [garbled for garbled in garblings(ref) if ref not in list_similar_refs(garbled)] == []


@given(st.from_regex(r"PAY-[0-9]{10}-[0-9]{2}", fullmatch=True))
def test_only_valid_references_are_similar_and_they_are_sorted(text: str) -> None:
    assert list_similar_refs(text) == tuple(sorted(filter(is_valid_ref, garblings(text))))


@pytest.mark.parametrize(
    ("text", "similar"),
    [
        pytest.param("PAY-0000000001-96", ["PAY-0000000001-95"], id="one"),
        pytest.param(
            "PAY-0000000001-92",
            ["PAY-0000000001-95", "PAY-0000000002-92", "PAY-0600000001-92"],
            id="several",
        ),
        pytest.param("PAY-0000000021-62", ["PAY-0000000012-62"], id="swapped-in-the-number"),
        pytest.param("PAY-0000000042-96", ["PAY-0000000042-69"], id="swapped-check-digits"),
        # Not PAY-0000000001-95, whose digits on both sides of the hyphen are swapped here.
        pytest.param("PAY-0000000009-15", [], id="swapped-across-the-hyphen"),
    ],
)
def test_similar_references_of_a_text(text: str, similar: list[str]) -> None:
    assert list_similar_refs(text) == tuple(similar)


@given(st.integers(0, 9_999_999_999))
def test_a_valid_reference_is_similar_to_nothing_not_even_to_itself(number: int) -> None:
    assert list_similar_refs(make_ref(number)) == ()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "PAY-123",
        "PAY-00000000012-34",
        "ORDER 77",
        "PAY-000000001-95",
        "pay-0000000001-96",
        "PAY-0000000001-96\n",
        "PAY-000000000\u0661-95",  # non-ASCII digit one, valid with an ASCII one in its place
    ],
)
def test_a_text_of_another_form_is_similar_to_nothing(text: str) -> None:
    assert list_similar_refs(text) == ()
