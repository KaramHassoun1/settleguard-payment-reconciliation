"""Gives `post_parts` its use case, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from config import settings
from domain.services.deliver_part import DeliverPart
from domain.services.flag_payment import FlagPayment
from domain.services.flag_section import FlagSection
from domain.services.post_facts import PostFacts
from domain.services.post_part import PostPart
from domain.services.reconcile_payment import ReconcilePayment
from external.aws import client as aws
from external.dynamodb.adapters.calendar import DynamoCalendar
from external.dynamodb.adapters.facts import DynamoFactStore
from external.dynamodb.adapters.ledger import DynamoLedger
from external.sqs.adapters.sender import SqsSender


@cache
def deliver_part() -> DeliverPart:
    dynamodb, table = aws.dynamodb_client(), settings.read(settings.TABLE_NAME)
    facts = DynamoFactStore(dynamodb, table)
    ledger = DynamoLedger(dynamodb, table)
    dead_letters = SqsSender(aws.sqs_client(), settings.read(settings.PARTS_DEAD_LETTERS_URL))
    reconcile = ReconcilePayment(cards=ledger, rows=ledger, exceptions=ledger)
    flag = FlagPayment(cards=ledger)
    # One value for both, so that a late window and a day message flag by the same rule.
    waiting_days = settings.read_waiting_days()
    post_facts = PostFacts(
        reconcile=reconcile,
        flag=flag,
        calendar=DynamoCalendar(dynamodb, table),
        waiting_days=waiting_days,
    )
    flag_section = FlagSection(waiting=ledger, flag=flag, waiting_days=waiting_days)
    post_part = PostPart(windows=facts, facts=facts, progress=facts, post_facts=post_facts)
    return DeliverPart(post_part=post_part, flag_section=flag_section, dead_letters=dead_letters)
