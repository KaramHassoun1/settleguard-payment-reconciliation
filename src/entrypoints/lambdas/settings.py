"""The environment variables of the functions, and how they are read."""

import os

from application.waiting import require_waiting_days

INBOX_BUCKET = "INBOX_BUCKET"
TABLE_NAME = "TABLE_NAME"
EVENTS_QUEUE_URL = "EVENTS_QUEUE_URL"
EVENTS_DEAD_LETTERS_URL = "EVENTS_DEAD_LETTERS_URL"
PARTS_QUEUE_URL = "PARTS_QUEUE_URL"
PARTS_DEAD_LETTERS_URL = "PARTS_DEAD_LETTERS_URL"
WAITING_DAYS = "WAITING_DAYS"


def read(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"the environment variable {name} is not set")
    return value


def read_waiting_days() -> int:
    """How many days a payment waits for its payout before it is flagged."""
    value = read(WAITING_DAYS)
    try:
        waiting_days = int(value)
        require_waiting_days(waiting_days)
    except ValueError as error:
        raise RuntimeError(f"the environment variable {WAITING_DAYS} is wrong: {error}") from error
    return waiting_days
