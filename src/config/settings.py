"""The environment variables of the functions, and how they are read."""

import os
import re

from domain.models.waiting_section import require_waiting_days

INBOX_BUCKET = "INBOX_BUCKET"
TABLE_NAME = "TABLE_NAME"
EVENTS_QUEUE_URL = "EVENTS_QUEUE_URL"
EVENTS_DEAD_LETTERS_URL = "EVENTS_DEAD_LETTERS_URL"
PARTS_QUEUE_URL = "PARTS_QUEUE_URL"
PARTS_DEAD_LETTERS_URL = "PARTS_DEAD_LETTERS_URL"
WAITING_DAYS = "WAITING_DAYS"


def read_setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"the environment variable {name} is not set")
    return value


def read_waiting_days() -> int:
    """How many days a payment waits for its payout before it is flagged."""
    value = read_setting(WAITING_DAYS)
    try:
        return parse_waiting_days(value)
    except ValueError as error:
        raise RuntimeError(f"the environment variable {WAITING_DAYS} is wrong: {error}") from error


def parse_waiting_days(text: str) -> int:
    """A number of waiting days. Raises ValueError for text that is none."""
    # int() alone would read "1_0" as 10, and take signs, spaces and the digits of other scripts.
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"waiting_days must be written with the digits 0 to 9: {text!r}")
    waiting_days = int(text)
    require_waiting_days(waiting_days)
    return waiting_days
