"""What every store for notices must do, in both of its roles."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from domain.models.errors import FactConflictError
from domain.models.events import MAX_TEXT_BYTES, Notice
from tests.assembly import AnyNotices

NOTICE = Notice(
    "N-12", date(2027, 1, 1), "New fee", "From 1 January the fee for EUR is 3.1% + 0.30."
)


def on(day: int, notice_id: str) -> Notice:
    """A notice of that day in January."""
    return replace(NOTICE, notice_id=notice_id, notice_date=date(2027, 1, day))


def test_a_notice_is_found_by_its_id(notices: AnyNotices) -> None:
    assert notices.find_notice("N-12") is None
    notices.add_notice(NOTICE)
    assert notices.find_notice("N-12") == NOTICE
    assert notices.find_notice("N-1") is None


def test_the_same_notice_again_changes_nothing(notices: AnyNotices) -> None:
    assert notices.add_notice(NOTICE) is True
    assert notices.add_notice(NOTICE) is False
    assert notices.list_newest_notices(None, None, 10) == [NOTICE]


@pytest.mark.parametrize(
    "changed", [{"text": "other"}, {"subject": "other"}, {"notice_date": date(2027, 1, 2)}]
)
def test_an_id_with_other_content_is_refused(notices: AnyNotices, changed: dict[str, Any]) -> None:
    notices.add_notice(NOTICE)
    with pytest.raises(FactConflictError, match="N-12"):
        notices.add_notice(replace(NOTICE, **changed))
    assert notices.find_notice("N-12") == NOTICE
    assert notices.list_newest_notices(None, None, 10) == [NOTICE]


def test_of_eight_racing_adds_one_is_new(notices: AnyNotices) -> None:
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(notices.add_notice, [NOTICE] * 8))
    assert sorted(results) == [False] * 7 + [True]
    assert notices.list_newest_notices(None, None, 10) == [NOTICE]


def test_a_text_is_read_back_as_it_was(notices: AnyNotices) -> None:
    # A quote has to be in the notice word for word, so nothing may be trimmed or replaced.
    odd = replace(NOTICE, notice_id="N#12$ü", text="  Gebühr:\t3,1 %\r\n\x1b[2K\x00 支払い\n")
    notices.add_notice(odd)
    assert notices.find_notice("N#12$ü") == odd
    assert notices.list_newest_notices(None, None, 10) == [odd]


FIRST, LOW, HIGH, LAST = on(1, "N-7"), on(2, "N-10"), on(2, "N-9"), on(3, "N-8")


@pytest.mark.parametrize(
    ("first", "last", "limit", "expected"),
    [
        (2, 3, 2, [LAST, LOW]),
        (2, 3, 10, [LAST, LOW, HIGH]),
        (2, 2, 10, [LOW, HIGH]),
        (None, 2, 10, [LOW, HIGH, FIRST]),
        (2, None, 10, [LAST, LOW, HIGH]),
        (None, None, 10, [LAST, LOW, HIGH, FIRST]),
        (4, None, 10, []),
        (3, 2, 10, []),
    ],
)
def test_the_newest_come_first_within_the_days_asked_for(
    notices: AnyNotices, first: int | None, last: int | None, limit: int, expected: list[Notice]
) -> None:
    for notice in (HIGH, FIRST, LAST, LOW):
        notices.add_notice(notice)

    def day(number: int | None) -> date | None:
        return None if number is None else date(2027, 1, number)

    assert notices.list_newest_notices(day(first), day(last), limit) == expected


def test_a_limit_cuts_the_list_and_changes_no_order(notices: AnyNotices) -> None:
    expected = [on(day, f"N-{number}{day}") for day in (3, 2, 1) for number in range(4)]
    for notice in expected:
        notices.add_notice(notice)
    for limit in range(1, len(expected) + 2):
        assert notices.list_newest_notices(None, None, limit) == expected[:limit], limit


def test_more_notices_than_one_page_holds_are_all_read(notices: AnyNotices) -> None:
    # A page of DynamoDB ends at 1 MB.
    longest = [replace(on(1, f"N-{n}"), text="x" * MAX_TEXT_BYTES) for n in range(100, 220)]
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(notices.add_notice, longest))
    assert notices.list_newest_notices(None, None, 1000) == longest
    assert notices.list_newest_notices(None, None, 115) == longest[:115]
