import pytest
from hypothesis import given
from hypothesis import strategies as st

from settleguard.domain.refs import is_valid_ref, make_ref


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
