"""The stages for late payments, each story on a table of its own.

Payments that are paid in the window after the sale, and payments that are never paid, which a day
message then flags. Apart, because DynamoDB Local keeps a table in memory until it is deleted.
"""

from __future__ import annotations

import time

from domain.models.events import DayStartedEvent
from domain.models.message_codec import work_from_json
from domain.models.waiting_section import WaitingSection
from domain.services.day_start_in_sections_service import DayStartInSectionsService
from domain.services.day_start_service import DayStartService
from domain.services.overdue_payment_service import OverduePaymentService
from domain.services.overdue_section_service import OverdueSectionService
from entrypoints.bench.checks import check_flagged, check_paid
from entrypoints.bench.report import LatePaymentResult, StageResult
from entrypoints.bench.stages import WORKERS, MessageOutbox, ProgressCounter, close, record, stage
from entrypoints.bench.wiring import BenchStores, temporary_stores
from synthetic.history import LateWindow, late_windows


def measure_late(
    payments: int, seed: int, facts_per_part: int | None
) -> tuple[dict[str, StageResult], LatePaymentResult]:
    """Time the four stages with `payments` payments each, and check what they leave.

    With `facts_per_part`, the windows are closed in parts and the day is handled in sections.
    """
    windows = late_windows(seed, payments, first_ref=1)
    posted, flagged = ProgressCounter(), ProgressCounter()
    stages: dict[str, StageResult] = {}
    closes: list[float] = []
    parts: list[float] = []
    sections: list[float] = []

    def post(stores: BenchStores, name: str, window: LateWindow) -> None:
        record(stores.facts, window.close.window_id, window.facts)
        posted.value = 0
        with stage(name, posted, payments) as timer:
            times = close(stores, window.close, facts_per_part)
        closes.append(times.close)
        parts.extend(times.parts)
        stages[name] = StageResult(payments, posted.value, "entries", timer.seconds)

    with temporary_stores(posted.add) as stores:
        post(stores, "sales", windows.sales)
        post(stores, "payouts", windows.payouts)
        with stage("check the late payments"):
            paid = check_paid(stores.ledger, windows)

    with temporary_stores(posted.add, on_change=flagged.add) as stores:
        post(stores, "unpaid", windows.unpaid)
        # Only the flags change cards from here on, without posting an entry.
        flagged.value = 0
        with stage("flag", flagged, payments) as timer:
            sections = _start_day(stores, windows.day, facts_per_part)
        stages["flag"] = StageResult(payments, flagged.value, "payments", timer.seconds)
        with stage("check the flags"):
            overdue = check_flagged(stores.ledger, windows)

    return stages, LatePaymentResult(
        payments=payments,
        parts=len(parts),
        slowest_close_seconds=max(closes),
        slowest_part_seconds=max(parts, default=0.0),
        sections=len(sections),
        slowest_section_seconds=max(sections, default=0.0),
        settlements=paid.settlements,
        open_after_payouts=paid.open_exceptions,
        waiting_after_payouts=paid.waiting,
        paid_entries_ok=paid.entries_ok,
        paid_ok=paid.ok,
        flagged=overdue.flagged,
        waiting_after_flags=overdue.waiting,
        flagged_entries_ok=overdue.entries_ok,
        flagged_ok=overdue.ok,
    )


def _start_day(
    stores: BenchStores, event: DayStartedEvent, facts_per_part: int | None
) -> list[float]:
    """Handle the day message, and return what each section took, if it went in sections."""
    _, ledger, calendar = stores
    overdue_section_service = OverdueSectionService(
        ledger, OverduePaymentService(payment_card_port=ledger), workers=WORKERS
    )
    if facts_per_part is None:
        DayStartService(calendar, overdue_section_service).start_day(event)
        return []
    outbox = MessageOutbox()
    DayStartInSectionsService(calendar, section_sender_port=outbox).start_day(event)
    seconds = []
    for message in outbox.messages:
        # Decoded from the message, as the function that flags a section gets it.
        section = work_from_json(message.body)
        if not isinstance(section, WaitingSection):
            raise RuntimeError(f"not a section of the waiting list: {section}")
        start = time.perf_counter()
        overdue_section_service.flag_section(section)
        seconds.append(time.perf_counter() - start)
    return seconds
