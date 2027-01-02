from io import BytesIO

import pytest
from botocore.exceptions import IncompleteReadError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from mypy_boto3_s3 import S3Client

from domain.services.file_splitting_service import FileSplitReport, FileSplittingService
from external.aws.client import build_s3_client
from external.s3.adapters.file_s3_adapter import FileS3Adapter, list_created_file_names
from tests.fakes import MessageInMemoryAdapter
from tests.simulated_aws import S3_TEST_MESSAGE, notification

BUCKET = "inbox-bucket"

KEYS = ["inbox/a b.jsonl", "inbox/a+b.jsonl", "inbox/été.jsonl", "inbox/100%.jsonl"]


@pytest.fixture
def client(aws: None) -> S3Client:
    client = build_s3_client()
    client.create_bucket(Bucket=BUCKET)
    return client


@pytest.mark.parametrize("key", KEYS)
def test_names_in_a_notification_are_decoded(client: S3Client, key: str) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=b"{a}\n")

    [name] = list_created_file_names(notification(key))

    assert name == key
    assert list(FileS3Adapter(client, BUCKET).list_file_lines(name)) == [b"{a}"]


def test_a_notification_can_name_several_files() -> None:
    assert list_created_file_names(notification(*KEYS)) == KEYS


def test_the_test_message_of_s3_names_no_file() -> None:
    assert list_created_file_names(S3_TEST_MESSAGE) == []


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
        list_created_file_names(text)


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

    assert list(FileS3Adapter(client, BUCKET).list_file_lines("inbox/f.jsonl")) == lines


def test_a_long_line_is_joined_across_chunks(client: S3Client) -> None:
    short = [b"%06d" % number + b"x" * 93 for number in range(5000)]
    lines = [*short, b"y" * 2_000_000, *short]
    content = b"".join(line + b"\n" for line in lines)
    assert len(content) > 3_000_000
    client.put_object(Bucket=BUCKET, Key="inbox/f.jsonl", Body=content)

    assert list(FileS3Adapter(client, BUCKET).list_file_lines("inbox/f.jsonl")) == lines


def test_a_download_that_breaks_off_does_not_pass_for_a_whole_file(client: S3Client) -> None:
    content = b"{a}\n{b}\n{c"
    # S3 announced one byte more than arrives.
    body = StreamingBody(BytesIO(content), content_length=len(content) + 1)
    with Stubber(client) as stub:
        stub.add_response("get_object", {"Body": body}, {"Bucket": BUCKET, "Key": "inbox/f.jsonl"})
        lines = FileS3Adapter(client, BUCKET).list_file_lines("inbox/f.jsonl")

        assert [next(lines), next(lines)] == [b"{a}", b"{b}"]
        with pytest.raises(IncompleteReadError):
            next(lines)


def test_a_file_from_windows_in_the_bucket_is_read_whole(client: S3Client) -> None:
    client.put_object(Bucket=BUCKET, Key="inbox/f.jsonl", Body=b"\xef\xbb\xbf{a}\r\n{b}")
    events, dead_letters = MessageInMemoryAdapter(), MessageInMemoryAdapter()

    report = FileSplittingService(FileS3Adapter(client, BUCKET), events, dead_letters).split_file(
        "inbox/f.jsonl"
    )

    assert report == FileSplitReport(sent=2, refused=0)
    assert [message.body for message in events.messages] == ["{a}", "{b}"]


def test_a_file_that_was_put_is_read_back(client: S3Client) -> None:
    files = FileS3Adapter(client, BUCKET)

    files.save_file("inbox/a b.jsonl", (line for line in ["{a}", "{é}"]))

    stored = client.get_object(Bucket=BUCKET, Key="inbox/a b.jsonl")["Body"].read()
    assert stored == "{a}\n{é}\n".encode()
    assert list(files.list_file_lines("inbox/a b.jsonl")) == [b"{a}", "{é}".encode()]
