"""Runs in which one action is overtaken by another, at each of its calls to a store."""

from collections.abc import Callable, Iterator, Sequence
from datetime import date
from functools import partial
from itertools import count, product

from domain.models.events import SettlementRow
from domain.models.matching import ReconException
from domain.models.payments import Card, Change, Closing
from tests.fakes import InMemoryCalendar, InMemoryLedger


class Turns:
    """Counts the calls to the stores that share it. At one of them something else goes first, from
    start to end.
    """

    def __init__(self) -> None:
        self.calls = 0
        self._at = 0
        self._overtake: Callable[[], None] = lambda: None

    def overtake_at(self, call: int, overtake: Callable[[], None]) -> None:
        """Counted from the next call on."""
        self.calls, self._at, self._overtake = 0, call, overtake

    def count(self) -> None:
        self.calls += 1
        if self.calls == self._at:
            self._overtake()


class OvertakenLedger(InMemoryLedger):
    def __init__(self, turns: Turns) -> None:
        super().__init__()
        self._turns = turns

    def card(self, payment_ref: str) -> Card:
        self._turns.count()
        return super().card(payment_ref)

    def apply(self, change: Change) -> bool:
        self._turns.count()
        return super().apply(change)

    def keep_rows(self, rows: Sequence[SettlementRow]) -> None:
        self._turns.count()
        super().keep_rows(rows)

    def kept_rows(self, payment_ref: str, window_id: str) -> list[SettlementRow]:
        self._turns.count()
        return super().kept_rows(payment_ref, window_id)

    def waiting_since(self, section: int, until: date) -> Iterator[str]:
        self._turns.count()
        return super().waiting_since(section, until)

    def open(self, e: ReconException) -> None:
        self._turns.count()
        super().open(e)

    def close(self, closing: Closing) -> None:
        self._turns.count()
        super().close(closing)


class OvertakenCalendar(InMemoryCalendar):
    def __init__(self, turns: Turns) -> None:
        super().__init__()
        self._turns = turns

    def advance(self, day: date) -> None:
        self._turns.count()
        super().advance(day)

    def latest(self) -> date | None:
        self._turns.count()
        return super().latest()


type Action = Callable[[InMemoryLedger, InMemoryCalendar], None]


def overtaken_runs(actions: Sequence[Action]) -> Iterator[InMemoryLedger]:
    """The ledger of every run in which one action is overtaken at one of its calls.

    It can be overtaken by itself too, as a queue may deliver a message to two workers at once.
    """
    for overtaken, overtaking in product(range(len(actions)), repeat=2):
        once = [a for n, a in enumerate(actions) if n not in (overtaken, overtaking)]
        # The one that overtakes can also be delivered again, before or after. Not in every run,
        # because a repeat can make up for what the race has missed.
        again = [a for n, a in enumerate(actions) if n != overtaken]
        for others in [once] if overtaken == overtaking else [once, again]:
            for before in range(len(others) + 1):
                earlier, later = others[:before], others[before:]
                yield from runs_overtaken(earlier, actions[overtaken], actions[overtaking], later)


def runs_overtaken(
    earlier: Sequence[Action], overtaken: Action, overtaking: Action, later: Sequence[Action]
) -> Iterator[InMemoryLedger]:
    """The ledger of one run for each call at which the action can be overtaken."""
    for at in count(1):
        turns = Turns()
        ledger, calendar = OvertakenLedger(turns), OvertakenCalendar(turns)
        for action in earlier:
            action(ledger, calendar)
        turns.overtake_at(at, partial(overtaking, ledger, calendar))
        overtaken(ledger, calendar)
        if turns.calls < at:
            assert at > 1
            return  # it was done before it could be overtaken
        for action in later:
            action(ledger, calendar)
        yield ledger
