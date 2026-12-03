from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable

import pytest

from cockpit import sessions


def _share(second: Callable[[], subprocess.CompletedProcess[str]]) -> tuple[dict[str, object], list[int], sessions.SharedRun]:
    """Run 1 is held while callers a and b ask, so both join run 2, whose outcome `second` gives."""
    gate = threading.Event()
    entered = threading.Event()
    runs: list[int] = []

    def run() -> subprocess.CompletedProcess[str]:
        runs.append(len(runs) + 1)
        number = len(runs)
        if number == 1:
            entered.set()
            gate.wait()
        if number == 2:
            return second()
        return subprocess.CompletedProcess([], 0, stdout=str(number), stderr="")

    shared = sessions.SharedRun(run)
    answers: dict[str, object] = {}

    def ask(name: str) -> None:
        try:
            answers[name] = shared().stdout
        except subprocess.SubprocessError as exc:
            answers[name] = exc

    threads = [threading.Thread(target=ask, args=(name,), daemon=True) for name in ("first", "a", "b")]
    try:
        threads[0].start()
        assert entered.wait(30)
        for thread in threads[1:]:
            thread.start()
        deadline = time.monotonic() + 30
        while len(shared._cond._waiters) < 2:  # type: ignore[attr-defined]
            assert time.monotonic() < deadline
            time.sleep(0.001)
    finally:
        gate.set()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    return answers, runs, shared


def test_callers_during_a_run_share_the_next_one() -> None:
    answers, runs, shared = _share(lambda: subprocess.CompletedProcess([], 0, stdout="2", stderr=""))
    assert answers == {"first": "1", "a": "2", "b": "2"}
    assert runs == [1, 2]
    assert shared().stdout == "3"


def test_a_failed_run_raises_for_each_caller_sharing_it() -> None:
    failure = subprocess.TimeoutExpired(["claude"], 30)

    def fail() -> subprocess.CompletedProcess[str]:
        raise failure

    answers, runs, shared = _share(fail)
    assert answers == {"first": "1", "a": failure, "b": failure}
    assert shared().stdout == "3"
    assert runs == [1, 2, 3]

