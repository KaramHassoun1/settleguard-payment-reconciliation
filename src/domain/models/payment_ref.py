"""Payment references of the form PAY-<10 digit number>-<2 check digits> (mod 97)."""

import re

_PATTERN = re.compile(r"PAY-([0-9]{10})-([0-9]{2})")
_MAX_NUMBER = 9_999_999_999


def make_ref(number: int) -> str:
    if not 0 <= number <= _MAX_NUMBER:
        raise ValueError(f"reference number out of range: {number}")
    check = 98 - (number * 100) % 97
    return f"PAY-{number:010d}-{check:02d}"


def is_valid_ref(ref: str) -> bool:
    parts = _PATTERN.fullmatch(ref)
    if parts is None:
        return False
    # Comparing with make_ref also rejects 00, 01 and 99, which pass a plain mod-97 test.
    return ref == make_ref(int(parts[1]))


def list_similar_refs(text: str) -> tuple[str, ...]:
    """The valid references that the text can stand for if one thing in it went wrong, sorted.

    Either one digit is another one, or two neighbours are swapped. Digits on both sides of a hyphen
    are not neighbours. The text itself is never among them. Empty if the text has not the form of a
    reference.
    """
    if _PATTERN.fullmatch(text) is None:
        return ()
    similar: set[str] = set()
    for i, char in enumerate(text):
        if not char.isdigit():
            continue
        before, after = text[:i], text[i + 1 :]
        similar.update(f"{before}{digit}{after}" for digit in range(10))
        if after[:1].isdigit():
            similar.add(f"{before}{after[0]}{char}{after[1:]}")
    return tuple(sorted(filter(is_valid_ref, similar - {text})))
