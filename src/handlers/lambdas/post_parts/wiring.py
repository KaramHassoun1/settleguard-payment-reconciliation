"""Gives `post_parts` its service, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from config import settings
from domain.services.fact_posting_service import FactPostingService
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.overdue_section_service import OverdueSectionService
from domain.services.payment_reconciliation_service import PaymentReconciliationService
from domain.services.window_part_delivery_service import WindowPartDeliveryService
from domain.services.window_part_posting_service import WindowPartPostingService
from external.aws import client as aws
from external.dynamodb.adapters.calendar_dynamodb_adapter import CalendarDynamoDbAdapter
from external.dynamodb.adapters.fact_dynamodb_adapter import FactDynamoDbAdapter
from external.dynamodb.adapters.ledger_dynamodb_adapter import LedgerDynamoDbAdapter
from external.sqs.adapters.message_sqs_adapter import MessageSqsAdapter


@cache
def build_window_part_delivery_service() -> WindowPartDeliveryService:
    dynamodb_client, table_name = (
        aws.build_dynamodb_client(),
        settings.read_setting(settings.TABLE_NAME),
    )
    fact_dynamodb_adapter = FactDynamoDbAdapter(dynamodb_client, table_name)
    ledger_dynamodb_adapter = LedgerDynamoDbAdapter(dynamodb_client, table_name)
    dead_letter_sender = MessageSqsAdapter(
        aws.build_sqs_client(), settings.read_setting(settings.PARTS_DEAD_LETTERS_URL)
    )
    payment_reconciliation_service = PaymentReconciliationService(
        payment_card_port=ledger_dynamodb_adapter,
        early_row_port=ledger_dynamodb_adapter,
        exception_writer_port=ledger_dynamodb_adapter,
    )
    overdue_payment_service = OverduePaymentService(payment_card_port=ledger_dynamodb_adapter)
    # One value for both, so that a late window and a day message flag by the same rule.
    waiting_days = settings.read_waiting_days()
    fact_posting_service = FactPostingService(
        payment_reconciliation_service=payment_reconciliation_service,
        overdue_payment_service=overdue_payment_service,
        calendar_port=CalendarDynamoDbAdapter(dynamodb_client, table_name),
        waiting_days=waiting_days,
    )
    overdue_section_service = OverdueSectionService(
        waiting_list_port=ledger_dynamodb_adapter,
        overdue_payment_service=overdue_payment_service,
        waiting_days=waiting_days,
    )
    window_part_posting_service = WindowPartPostingService(
        window_state_port=fact_dynamodb_adapter,
        fact_reader_port=fact_dynamodb_adapter,
        window_part_progress_port=fact_dynamodb_adapter,
        fact_posting_service=fact_posting_service,
    )
    return WindowPartDeliveryService(
        window_part_posting_service=window_part_posting_service,
        overdue_section_service=overdue_section_service,
        dead_letter_sender_port=dead_letter_sender,
    )
