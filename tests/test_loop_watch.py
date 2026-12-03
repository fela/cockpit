import asyncio
import logging
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cockpit import loop_watch


def freeze_the_loop() -> None:
    # Busy, so the freeze uses processor time and reads as a frozen loop even when the freeze check wakes late.
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        pass


async def run_with_a_freeze() -> None:
    # A limit that allows for scheduling jitter.
    watcher = asyncio.create_task(loop_watch.watch(0.5))
    await asyncio.sleep(0.1)
    freeze_the_loop()
    await asyncio.sleep(0.3)
    watcher.cancel()


def test_a_frozen_loop_logs_once_what_it_runs(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="cockpit.loop_watch"):
        asyncio.run(run_with_a_freeze())
    logged = "\n".join(f"{record.levelname} {record.getMessage()}" for record in caplog.records)
    # A machine loaded enough to starve the busy loop makes the freeze a likely server stall, with the stack as info.
    assert len(freezes(logged, at_least=0.0)) == 1, logged
    assert "freeze_the_loop" in logged


# The paused process is a disposable child that stops itself, as an overloaded machine would stop it. pytest resumes it
# from outside, under a deadline, so a failed handshake fails the test instead of leaving a process stopped.
PAUSED_CHILD = """
import asyncio, logging, os, signal, sys, time
from cockpit import loop_watch

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")


def pause_the_process():
    os.kill(os.getpid(), signal.SIGSTOP)
    # The loop stays frozen after resuming, so the freeze check runs before the next tick even on a busy machine.
    time.sleep(2.0)


async def main():
    watcher = asyncio.create_task(loop_watch.watch(0.2))
    await asyncio.sleep(0.1)
    pause_the_process()
    await asyncio.sleep(0.3)
    watcher.cancel()


asyncio.run(main())
"""


def wait_until_stopped(pid: int, deadline: float) -> None:
    while time.monotonic() < deadline:
        waited, status = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
        if waited:
            assert os.WIFSTOPPED(status), f"the child ended before it stopped, with status {status}"
            return
        time.sleep(0.01)
    raise AssertionError("the child did not stop within 10 s")


# An idle loop that the test pauses from outside. On resuming, the loop can tick before the freeze check looks.
IDLE_CHILD = """
import asyncio, logging, sys, time
from cockpit import loop_watch

# Each line ends with the thread that logged it, so the test can tell the loop's report from the freeze check's.
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s [%(threadName)s]")
current_frames = sys._current_frames


def slow_current_frames():
    # The freeze check samples the stack slowly, so the loop always ticks first after the pause, the case under test.
    time.sleep(0.5)
    return current_frames()


sys._current_frames = slow_current_frames


async def main():
    watcher = asyncio.create_task(loop_watch.watch(0.2))
    await asyncio.sleep(0.1)
    print("idle", flush=True)
    # The loop idles until the test has paused and resumed this process and says to go on.
    go = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_reader(sys.stdin, go.set)
    await go.wait()
    loop.remove_reader(sys.stdin)
    # Long enough for the slow freeze check to finish its sample and try to log the pause a second time.
    await asyncio.sleep(1.0)
    watcher.cancel()


asyncio.run(main())
"""


def run_paused(script: str, stopped_by_test: bool) -> str:
    """Runs a child that is stopped for 1 s, by itself or by the test, and returns its log."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    # Leaving the block closes the pipes and waits for the child, which the kill ends even while it is stopped.
    with subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    ) as child:
        try:
            if stopped_by_test:
                assert child.stdout is not None
                assert child.stdout.readline() == "idle\n"
                child.send_signal(signal.SIGSTOP)
            wait_until_stopped(child.pid, time.monotonic() + 10)
            time.sleep(1.0)
            child.send_signal(signal.SIGCONT)
            _, logged = child.communicate("go\n", timeout=30)
        finally:
            child.kill()
    assert child.returncode == 0, logged
    return logged


def freezes(logged: str, at_least: float) -> list[str]:
    """The freeze lines of either kind for freezes of at least `at_least` seconds."""
    return [
        line
        for line in logged.splitlines()
        if (found := re.match(r"ERROR (Cockpit stalled|event loop frozen) for ([0-9.]+) s", line))
        and float(found[2]) >= at_least
    ]


def test_a_paused_process_is_logged_as_a_likely_server_stall() -> None:
    logged = run_paused(PAUSED_CHILD, stopped_by_test=False)
    # Scheduling jitter can stall the child past the watcher's short limit, so only
    # freezes as long as the test's 1 s pause count. A second report of that pause, of either kind, counts too.
    paused = freezes(logged, at_least=1.0)
    assert len(paused) == 1, logged
    assert "likely paused by an overloaded server" in paused[0]
    assert "pause_the_process" in logged


def test_a_pause_of_an_idle_loop_is_logged_once() -> None:
    logged = run_paused(IDLE_CHILD, stopped_by_test=True)
    # Scheduling jitter can stall the child past the watcher's short limit, so only
    # freezes as long as the test's 1 s pause count. A second report of that pause, of either kind, counts too.
    paused = freezes(logged, at_least=1.0)
    assert len(paused) == 1, logged
    assert "likely paused by an overloaded server" in paused[0]
    assert paused[0].endswith("[MainThread]"), logged


async def run_without_a_freeze() -> None:
    # A limit well above scheduling jitter.
    watcher = asyncio.create_task(loop_watch.watch(1.0))
    await asyncio.sleep(1.5)
    watcher.cancel()


def test_a_running_loop_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="cockpit.loop_watch"):
        asyncio.run(run_without_a_freeze())
    assert not caplog.records
