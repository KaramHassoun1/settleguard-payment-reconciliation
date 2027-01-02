"""The function that Lambda calls with the notifications of the inbox."""

from collections import Counter

from domain.services.file_splitting_service import FileSplittingService
from external.s3.adapters.file_s3_adapter import list_created_file_names
from handlers.lambdas.batch import BatchResponse, SqsEvent, SqsRecord, handle_messages
from handlers.lambdas.split_files import wiring


def split_files(event: SqsEvent, context: object) -> BatchResponse:
    return handle_files(event, wiring.build_file_splitting_service())


def handle_files(event: SqsEvent, file_splitting_service: FileSplittingService) -> BatchResponse:
    """Split the files that each notification from S3 names."""

    def split_all(record: SqsRecord) -> Counter[str]:
        counts: Counter[str] = Counter()
        for name in list_created_file_names(record["body"]):
            report = file_splitting_service.split_file(name)
            counts.update(files=1, sent=report.sent, refused=report.refused)
        return counts

    return handle_messages(event, split_all, ("files", "sent", "refused"))
