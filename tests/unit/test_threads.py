import threading

import pytest

from domain.services.shared.threads import run_for_each


@pytest.mark.parametrize("workers", [1, 8])
def test_the_action_runs_once_for_every_item(workers: int) -> None:
    done: list[int] = []
    run_for_each(done.append, iter(range(2500)), workers)
    assert sorted(done) == list(range(2500))


def test_one_worker_uses_the_calling_thread_and_keeps_the_order() -> None:
    done: list[tuple[int, threading.Thread]] = []
    run_for_each(lambda item: done.append((item, threading.current_thread())), range(20), workers=1)
    assert done == [(item, threading.current_thread()) for item in range(20)]


@pytest.mark.parametrize(("workers", "at_most"), [(1, 4), (8, 1000)])
def test_a_failure_reaches_the_caller_and_stops_the_rest(workers: int, at_most: int) -> None:
    started: list[int] = []

    def fail_at_the_fourth(item: int) -> None:
        started.append(item)
        if item == 3:
            raise ConnectionError("no answer")

    with pytest.raises(ConnectionError, match="no answer"):
        run_for_each(fail_at_the_fourth, range(5000), workers)

    # Threads may have taken more of the items that were queued for them, but no later ones.
    assert 4 <= len(started) <= at_most
