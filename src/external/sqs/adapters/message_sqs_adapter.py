"""Sends messages to one SQS queue, in batches, until every message is accepted."""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from domain.models.message import OutgoingMessage
from domain.ports.message_sender_port import MessageSenderPort

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient
    from mypy_boto3_sqs.type_defs import SendMessageBatchRequestEntryTypeDef

# The limits of one SendMessageBatch request.
_MAX_ENTRIES = 10
_MAX_BATCH_BYTES = 1_048_576
# The longest delay SQS allows. It refuses a message that asks for more.
_MAX_DELAY_SECONDS = 900

_MAX_ATTEMPTS = 5
_FIRST_DELAY_SECONDS = 0.1
_TYPE = "String"


class MessageSendError(Exception):
    """SQS kept refusing some messages of a batch."""


class MessageSqsAdapter(MessageSenderPort):
    """Several workers send batches at the same time."""

    def __init__(
        self,
        client: SQSClient,
        queue_url: str,
        *,
        workers: int = 1,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._queue_url = queue_url
        self._workers = workers
        self._sleep = sleep

    def send_messages(self, messages: Iterable[OutgoingMessage]) -> None:
        batches = _batches(messages)
        if self._workers == 1:
            for batch in batches:
                self._send_batch(batch)
            return
        with ThreadPoolExecutor(self._workers) as pool:
            # Going through the results raises the error of a batch that failed.
            for _ in pool.map(self._send_batch, batches):
                pass

    def _send_batch(self, entries: list[SendMessageBatchRequestEntryTypeDef]) -> None:
        attempt = 1
        while True:
            # A request can succeed as a whole and still refuse some of its messages.
            response = self._client.send_message_batch(QueueUrl=self._queue_url, Entries=entries)
            failed = response.get("Failed", [])
            if not failed:
                return
            if attempt == _MAX_ATTEMPTS:
                codes = ", ".join(sorted({failure["Code"] for failure in failed}))
                raise MessageSendError(
                    f"{len(failed)} messages were not sent in {attempt} attempts: {codes}"
                )
            refused = {failure["Id"] for failure in failed}
            entries = [entry for entry in entries if entry["Id"] in refused]
            jitter = random.uniform(1, 1.5)  # noqa: S311 - not a secret
            self._sleep(_FIRST_DELAY_SECONDS * 2 ** (attempt - 1) * jitter)
            attempt += 1


def _batches(
    messages: Iterable[OutgoingMessage],
) -> Iterator[list[SendMessageBatchRequestEntryTypeDef]]:
    batch: list[SendMessageBatchRequestEntryTypeDef] = []
    size = 0
    for message in messages:
        message_size = _size(message)
        if batch and (len(batch) == _MAX_ENTRIES or size + message_size > _MAX_BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(
            {
                # Unique within its batch, which is all SQS asks.
                "Id": str(len(batch)),
                "MessageBody": message.body,
                "DelaySeconds": min(message.delay_seconds, _MAX_DELAY_SECONDS),
                "MessageAttributes": {
                    name: {"DataType": _TYPE, "StringValue": value}
                    for name, value in message.attributes.items()
                },
            }
        )
        size += message_size
    if batch:
        yield batch


def _size(message: OutgoingMessage) -> int:
    """The bytes that SQS counts against the limit of a request."""
    attributes = sum(
        len(name.encode()) + len(_TYPE) + len(value.encode())
        for name, value in message.attributes.items()
    )
    return len(message.body.encode()) + attributes
