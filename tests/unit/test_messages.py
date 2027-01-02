"""What text a queue can carry, and the dead letters built from it."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from domain.models.message import (
    MAX_ATTRIBUTE_CHARS,
    MAX_BODY_BYTES,
    OutgoingMessage,
    build_dead_letter,
    can_carry,
    escape_text,
)

# Surrogates too, which `st.text()` leaves out and which a JSON body can hold.
ANY_TEXT = st.text(st.characters(exclude_categories=()))


@pytest.mark.parametrize("bad", ["\x00", "\x01", "\x1f", "\ufffe", "\uffff", "\ud800"])
def test_text_that_a_queue_refuses_is_escaped(bad: str) -> None:
    assert not can_carry(bad)
    assert can_carry(escape_text(f"a{bad}b", 100))


def test_an_escaped_character_is_written_as_python_writes_it() -> None:
    assert escape_text("\x00 \ud800 \uffff", 100) == "\\x00 \\ud800 \\uffff"


def test_characters_that_a_queue_carries_stay_as_they_are() -> None:
    text = "\t\n\r a\\b é € \ud7ff \ue000 \ufffd \U00010000 \U0010ffff"

    assert can_carry(text)
    assert escape_text(text, 100) == text


def test_the_size_limit_counts_bytes_of_utf_8() -> None:
    full = "é" * (MAX_BODY_BYTES // 2)

    assert can_carry(full)
    assert not can_carry(full + "a")


def test_only_a_cut_is_marked_and_the_mark_fits_in_the_limit() -> None:
    assert escape_text("abcdef", 6) == "abcdef"
    assert escape_text("abcdefg", 6) == "abc..."
    # The limit is on the escaped text.
    assert escape_text("\x00\x00", 7) == "\\x00..."


@given(ANY_TEXT, st.integers(min_value=3, max_value=50))
def test_escaped_text_can_be_carried_within_its_limit(text: str, limit: int) -> None:
    escaped = escape_text(text, limit)

    assert can_carry(escaped)
    assert len(escaped) <= limit


def test_a_dead_letter_keeps_a_body_and_details_that_can_be_carried() -> None:
    assert build_dead_letter("body", "why", window="w1") == OutgoingMessage(
        "body", 0, {"reason": "why", "window": "w1"}
    )


def test_an_empty_detail_is_left_out() -> None:
    assert build_dead_letter("body", "why", window="").attributes == {"reason": "why"}


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("a\x00" * 100_000, id="refused characters"),
        pytest.param("a" * (MAX_BODY_BYTES + 1), id="too large"),
    ],
)
def test_a_body_that_cannot_be_carried_is_escaped_and_cut(body: str) -> None:
    sent = build_dead_letter(body, "why").body

    assert can_carry(sent)
    assert len(sent) == 100_000
    assert sent.endswith("...")


@given(ANY_TEXT, ANY_TEXT, ANY_TEXT)
def test_a_dead_letter_can_always_be_carried(body: str, reason: str, detail: str) -> None:
    message = build_dead_letter(body, reason, detail=detail)

    assert can_carry(message.body)
    for value in message.attributes.values():
        assert value
        assert can_carry(value)
        assert len(value) <= MAX_ATTRIBUTE_CHARS
