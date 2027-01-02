"""Gives `split_files` its service, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from config import settings
from domain.services.file_splitting_service import FileSplittingService
from external.aws import client as aws
from external.s3.adapters.file_s3_adapter import FileS3Adapter
from external.sqs.adapters.message_sqs_adapter import MessageSqsAdapter

# Threads that send the lines of a file.
_SENDERS = 8


@cache
def build_file_splitting_service() -> FileSplittingService:
    sqs_client = aws.build_sqs_client()
    return FileSplittingService(
        file_reader_port=FileS3Adapter(
            aws.build_s3_client(), settings.read_setting(settings.INBOX_BUCKET)
        ),
        event_sender_port=MessageSqsAdapter(
            sqs_client, settings.read_setting(settings.EVENTS_QUEUE_URL), workers=_SENDERS
        ),
        dead_letter_sender_port=MessageSqsAdapter(
            sqs_client, settings.read_setting(settings.EVENTS_DEAD_LETTERS_URL), workers=_SENDERS
        ),
    )
