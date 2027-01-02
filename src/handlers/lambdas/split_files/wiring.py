"""Gives `split_files` its use case, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from config import settings
from domain.services.split_file import SplitFile
from external.aws import client as aws
from external.s3.adapters.files import S3Files
from external.sqs.adapters.sender import SqsSender

# Threads that send the lines of a file.
_SENDERS = 8


@cache
def split_file() -> SplitFile:
    sqs = aws.sqs_client()
    return SplitFile(
        files=S3Files(aws.s3_client(), settings.read(settings.INBOX_BUCKET)),
        events=SqsSender(sqs, settings.read(settings.EVENTS_QUEUE_URL), workers=_SENDERS),
        dead_letters=SqsSender(
            sqs, settings.read(settings.EVENTS_DEAD_LETTERS_URL), workers=_SENDERS
        ),
    )
