"""The stages for late payments, each story on a table of its own.

Payments that are paid in the window after the sale, and payments that are never paid, which a day
message then flags. Apart, because DynamoDB Local keeps a table in memory until it is deleted.
"""

from __future__ import annotations

import time

from application.codec import work_from_json
from application.use_cases.flag_payment import FlagPayment
from application.use_cases.flag_section import FlagSection
from application.use_cases.start_day import StartDay
from application.use_cases.start_day_in_sections import StartDayInSections
from application.waiting import Section
from domain.events import DayStarted
from entrypoints.bench.checks import check_flagged, check_paid
from entrypoints.bench.report import LateResult, StageResult
from entrypoints.bench.stages import WORKERS, Outbox, Tally, close, record, stage
from entrypoints.bench.wiring import Stores, temporary_stores
from synthetic.history import LateWindow, late_windows


def measure_late(
    payments: int, seed: int, facts_per_part: int | None
) -> tuple[dict[str, StageResult], LateResult]:
    """Time the four stages with `payments` payments each, and check what they leave.

    With `facts_per_part`, the windows are closed in parts and the day is handled in sections.
    """
    windows = late_windows(seed, payments, first_ref=1)
    posted, flagged = Tally(), Tally()
    stages: dict[str, StageResult] = {}
    closes: list[float] = []
    parts: list[float] = []
    sections: list[float] = []

    def post(stores: Stores, name: str, window: LateWindow) -> None:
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

    return stages, LateResult(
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


def _start_day(stores: Stores, event: DayStarted, facts_per_part: int | None) -> list[float]:
    """Handle the day message, and return what each section took, if it went in sections."""
    _, ledger, calendar = stores
    flag_section = FlagSection(ledger, FlagPayment(cards=ledger), workers=WORKERS)
    if facts_per_part is None:
        StartDay(calendar, flag_section)(event)
        return []
    outbox = Outbox()
    StartDayInSections(calendar, sections=outbox)(event)
    seconds = []
    for message in outbox.messages:
        # Decoded from the message, as the function that flags a section gets it.
        section = work_from_json(message.body)
        if not isinstance(section, Section):
            raise RuntimeError(f"not a section of the waiting list: {section}")
        start = time.perf_counter()
        flag_section(section)
        seconds.append(time.perf_counter() - start)
    return seconds
