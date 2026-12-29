"""Gives each function that Lambda calls its use case, on the adapters that the environment names.

A use case is built at the first call and kept for the life of the process. A function calls only
one of these.
"""

import os
from functools import cache

from adapters import aws
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from adapters.s3.files import S3Files
from adapters.sqs.sender import SqsSender
from application.use_cases.close_in_parts import CloseInParts
from application.use_cases.deliver_event import DeliverEvent
from application.use_cases.deliver_part import DeliverPart
from application.use_cases.handle_event import HandleEvent
from application.use_cases.post_part import PostPart
from application.use_cases.record_fact import RecordFact
from application.use_cases.split_file import SplitFile

# The environment variables that name what the functions work on.
INBOX_BUCKET = "INBOX_BUCKET"
TABLE_NAME = "TABLE_NAME"
EVENTS_QUEUE_URL = "EVENTS_QUEUE_URL"
EVENTS_DEAD_LETTERS_URL = "EVENTS_DEAD_LETTERS_URL"
PARTS_QUEUE_URL = "PARTS_QUEUE_URL"
PARTS_DEAD_LETTERS_URL = "PARTS_DEAD_LETTERS_URL"

# Threads that send the lines of a file.
_SENDERS = 8


@cache
def split_file() -> SplitFile:
    sqs = aws.sqs_client()
    return SplitFile(
        files=S3Files(aws.s3_client(), _setting(INBOX_BUCKET)),
        events=SqsSender(sqs, _setting(EVENTS_QUEUE_URL), workers=_SENDERS),
        dead_letters=SqsSender(sqs, _setting(EVENTS_DEAD_LETTERS_URL), workers=_SENDERS),
    )


@cache
def deliver_event() -> DeliverEvent:
    sqs = aws.sqs_client()
    facts = DynamoFactStore(aws.dynamodb_client(), _setting(TABLE_NAME))
    events = SqsSender(sqs, _setting(EVENTS_QUEUE_URL))
    parts = SqsSender(sqs, _setting(PARTS_QUEUE_URL))
    dead_letters = SqsSender(sqs, _setting(EVENTS_DEAD_LETTERS_URL))
    close = CloseInParts(windows=facts, progress=facts, parts=parts)
    handle_event = HandleEvent(record_fact=RecordFact(facts=facts), close=close)
    return DeliverEvent(handle_event=handle_event, events=events, dead_letters=dead_letters)


@cache
def deliver_part() -> DeliverPart:
    dynamodb, table = aws.dynamodb_client(), _setting(TABLE_NAME)
    facts = DynamoFactStore(dynamodb, table)
    ledger = DynamoLedger(dynamodb, table)
    dead_letters = SqsSender(aws.sqs_client(), _setting(PARTS_DEAD_LETTERS_URL))
    post_part = PostPart(
        windows=facts, facts=facts, progress=facts, journal=ledger, exceptions=ledger
    )
    return DeliverPart(post_part=post_part, dead_letters=dead_letters)


def _setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"the environment variable {name} is not set")
    return value
