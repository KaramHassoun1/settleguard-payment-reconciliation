"""The environment variables that the functions get, and how they are read."""

import os

# The environment variables that name what the functions work on.
INBOX_BUCKET = "INBOX_BUCKET"
TABLE_NAME = "TABLE_NAME"
EVENTS_QUEUE_URL = "EVENTS_QUEUE_URL"
EVENTS_DEAD_LETTERS_URL = "EVENTS_DEAD_LETTERS_URL"
PARTS_QUEUE_URL = "PARTS_QUEUE_URL"
PARTS_DEAD_LETTERS_URL = "PARTS_DEAD_LETTERS_URL"


def read(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"the environment variable {name} is not set")
    return value
