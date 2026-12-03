"""How long the page's state took to build over each hour, in one log line (SPEC TRACK-18).

The server logs each build of 500 ms or more with its phases; this line counts every build, so the median shows too.
Times gather in memory, and the first build after an hour has passed writes the line, naming the time it covers.
A stopping server writes the line for the builds it has gathered, so a deploy within the hour keeps them.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time

log = logging.getLogger(__name__)

HOUR_SECONDS = 3600
SLOW_MS = 500


class Hourly:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.builds: list[tuple[int, list[tuple[str, int]]]] = []

    def add(self, elapsed_ms: int, phases: list[tuple[str, int]]) -> None:
        with self.lock:
            self.builds.append((elapsed_ms, phases))
            if time.monotonic() - self.started < HOUR_SECONDS:
                return
            builds, started, now = self.take()
        write(builds, started, now)

    def flush(self) -> None:
        with self.lock:
            builds, started, now = self.take()
        if builds:
            write(builds, started, now)

    def take(self) -> tuple[list[tuple[int, list[tuple[str, int]]]], float, float]:
        now = time.monotonic()
        builds, self.builds, started, self.started = self.builds, [], self.started, now
        return builds, started, now


def write(builds: list[tuple[int, list[tuple[str, int]]]], started: float, now: float) -> None:
    log.info("state builds over the last %s: %s", window(now - started), summary(builds))


def window(seconds: float) -> str:
    """A server stopping soon after its last line covers under a minute, which in minutes would read as 0."""
    if seconds < 60:
        return f"{round(seconds)} seconds"
    return f"{round(seconds / 60)} minutes"


def summary(builds: list[tuple[int, list[tuple[str, int]]]]) -> str:
    totals = [elapsed for elapsed, _ in builds]
    by_phase: dict[str, list[int]] = {}
    for _, phases in builds:
        for name, ms in phases:
            by_phase.setdefault(name, []).append(ms)
    return "; ".join([
        f"{len(builds)} build{'' if len(builds) == 1 else 's'}, {sum(total >= SLOW_MS for total in totals)} of {SLOW_MS} ms or more",
        f"total {spread(totals)}",
        *(f"{name} {spread(times)}" for name, times in by_phase.items()),
    ])


def spread(times: list[int]) -> str:
    ordered = sorted(times)
    return f"median {statistics.median(ordered):.0f}, 90th {ordered[len(ordered) * 9 // 10]}, max {ordered[-1]} ms"
