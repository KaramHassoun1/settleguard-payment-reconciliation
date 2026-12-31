"""Gives `post_parts` its use case, on the adapters that the environment names.

It is built at the first call and kept for the life of the process.
"""

from functools import cache

from adapters import aws
from adapters.dynamodb.calendar import DynamoCalendar
from adapters.dynamodb.facts import DynamoFactStore
from adapters.dynamodb.ledger import DynamoLedger
from adapters.sqs.sender import SqsSender
from application.use_cases.deliver_part import DeliverPart
from application.use_cases.flag_payment import FlagPayment
from application.use_cases.flag_section import FlagSection
from application.use_cases.post_facts import PostFacts
from application.use_cases.post_part import PostPart
from application.use_cases.reconcile_payment import ReconcilePayment
from entrypoints.lambdas import settings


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
