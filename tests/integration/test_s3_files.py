import json
from urllib.parse import quote_plus

import pytest
from mypy_boto3_s3 import S3Client

from settleguard.adapters.aws import s3_client
from settleguard.adapters.s3.files import S3Files, created_names
from settleguard.application.files import SplitReport, split_file
from tests.fakes import RecordingSender

BUCKET = "inbox-bucket"

KEYS = ["inbox/a b.jsonl", "inbox/a+b.jsonl", "inbox/été.jsonl", "inbox/100%.jsonl"]


@pytest.fixture
def client(aws: None) -> S3Client:
    client = s3_client()
    client.create_bucket(Bucket=BUCKET)
    return client


def notification(*keys: str) -> str:
    """What S3 puts on a queue for new objects, with the keys encoded as S3 does."""
    return json.dumps(
        {
            "Records": [
                {
                    "eventName": "ObjectCreated:Put",
                    "s3": {
                        "bucket": {"name": BUCKET},
                        "object": {"key": quote_plus(key, safe="/")},
                    },
                }
                for key in keys
            ]
        }
    )


@pytest.mark.parametrize("key", KEYS)
def test_names_in_a_notification_are_decoded(client: S3Client, key: str) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=b"{a}\n")

    [name] = created_names(notification(key))

    assert name == key
    assert list(S3Files(client, BUCKET).lines(name)) == [b"{a}"]


def test_a_notification_can_name_several_files() -> None:
    assert created_names(notification(*KEYS)) == KEYS


def test_the_test_message_of_s3_names_no_file() -> None:
    message = {"Service": "Amazon S3", "Event": "s3:TestEvent", "Bucket": BUCKET}

    assert created_names(json.dumps(message)) == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not JSON",
        "[]",
        '"Records"',
        "{}",
        '{"Records": null}',
        '{"Records": {}}',
        '{"Records": ["a"]}',
        '{"Records": [{}]}',
        '{"Records": [{"s3": {"object": {"key": 5}}}]}',
    ],
)
def test_anything_else_is_not_a_notification(text: str) -> None:
    with pytest.raises(ValueError, match="not a notification"):
        created_names(text)


@pytest.mark.parametrize(
    ("content", "lines"),
    [
        (b"", []),
        (b"a", [b"a"]),
        (b"a\n", [b"a"]),
        (b"a\r\n\nb\rc\n", [b"a\r", b"", b"b\rc"]),
        (b"\n\n", [b"", b""]),
    ],
)
def test_lines_end_at_a_newline_only(client: S3Client, content: bytes, lines: list[bytes]) -> None:
    client.put_object(Bucket=BUCKET, Key="inbox/f.jsonl", Body=content)

    assert list(S3Files(client, BUCKET).lines("inbox/f.jsonl")) == lines


def test_a_long_line_is_joined_across_chunks(client: S3Client) -> None:
    short = [b"%06d" % number + b"x" * 93 for number in range(5000)]
    lines = [*short, b"y" * 2_000_000, *short]
    content = b"".join(line + b"\n" for line in lines)
    assert len(content) > 3_000_000
    client.put_object(Bucket=BUCKET, Key="inbox/f.jsonl", Body=content)

    assert list(S3Files(client, BUCKET).lines("inbox/f.jsonl")) == lines


def test_a_file_from_windows_in_the_bucket_is_read_whole(client: S3Client) -> None:
    client.put_object(Bucket=BUCKET, Key="inbox/f.jsonl", Body=b"\xef\xbb\xbf{a}\r\n{b}")
    events, dead_letters = RecordingSender(), RecordingSender()

    report = split_file(S3Files(client, BUCKET), "inbox/f.jsonl", events, dead_letters)

    assert report == SplitReport(sent=2, refused=0)
    assert [message.body for message in events.messages] == ["{a}", "{b}"]
