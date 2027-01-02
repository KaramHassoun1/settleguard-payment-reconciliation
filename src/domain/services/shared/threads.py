"""Running one action on many items at once."""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

# Bounds the work that is queued for the threads, and so what is left to cancel after a failure.
_BATCH_SIZE = 1000


def run_for_each[T](action: Callable[[T], object], items: Iterable[T], workers: int) -> None:
    """Run the action on every item. The first failure is raised once running actions end."""
    if workers == 1:
        for item in items:
            action(item)
        return
    with ThreadPoolExecutor(workers) as pool:
        for batch in batched(items, _BATCH_SIZE, strict=False):
            # Reading the results is what raises a failure, and it cancels the rest of the batch.
            list(pool.map(action, batch))
