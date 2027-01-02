"""Reads and writes files in one S3 bucket, and reads the notifications that name them."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import closing
from typing import TYPE_CHECKING
from urllib.parse import unquote_plus

from domain.ports.file_reader_port import FileReaderPort

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_CHUNK_BYTES = 64 * 1024


class FileS3Adapter(FileReaderPort):
    """`put` is for the AWS check, as no function writes files."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def list_file_lines(self, name: str) -> Iterator[bytes]:
        body = self._client.get_object(Bucket=self._bucket, Key=name)["Body"]
        with closing(body):
            # The pieces of the line that the chunks read so far have not ended.
            pieces: list[bytes] = []
            for chunk in body.iter_chunks(_CHUNK_BYTES):
                first, *rest = chunk.split(b"\n")
                pieces.append(first)
                if rest:
                    yield b"".join(pieces)
                    yield from rest[:-1]
                    pieces = [rest[-1]]
            if last := b"".join(pieces):
                yield last

    def save_file(self, name: str, lines: Iterable[str]) -> None:
        """Write a file with a newline after each line, replacing any file of that name."""
        content = "".join(f"{line}\n" for line in lines).encode()
        self._client.put_object(Bucket=self._bucket, Key=name, Body=content)


def list_created_file_names(notification: str) -> list[str]:
    """The names of the new files in a notification from S3. Its test message names none.

    Raises ValueError for anything else.
    """
    try:
        message = json.loads(notification)
        if message.get("Event") == "s3:TestEvent":
            return []
        records = message["Records"]
        if not isinstance(records, list):
            raise TypeError("Records is not a list")
        # S3 encodes names as in a form, with + for a space.
        return [unquote_plus(record["s3"]["object"]["key"]) for record in records]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"not a notification from S3: {error!r}") from error
