"""The function that Lambda calls with the notifications of the inbox."""

from collections import Counter

from adapters.s3.files import created_names
from application.use_cases.split_file import SplitFile
from entrypoints.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_each
from entrypoints.lambdas.split_files import wiring


def split_files(event: SqsEvent, context: object) -> BatchResponse:
    return handle_files(event, wiring.split_file())


def handle_files(event: SqsEvent, split_file: SplitFile) -> BatchResponse:
    """Split the files that each notification from S3 names."""

    def split_all(record: SqsRecord) -> Counter[str]:
        counts: Counter[str] = Counter()
        for name in created_names(record["body"]):
            report = split_file(name)
            counts.update(files=1, sent=report.sent, refused=report.refused)
        return counts

    return handle_each(event, split_all, ("files", "sent", "refused"))
