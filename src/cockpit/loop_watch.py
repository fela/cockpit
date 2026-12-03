"""Names the code that freezes the server's event loop. While the loop is frozen, no request is answered and every
connector check's timeout runs out, so each freeze logs, once, what the loop thread is running.

An overloaded machine can pause the whole process too, and then the stack shows only where the pause caught the
loop. Those freezes log a line of their own, so they are read as server load instead of a bug in the code shown."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import traceback

log = logging.getLogger(__name__)


def log_stall(late: float, used: float) -> None:
    # One line, so the error list counts every such stall as one kind wherever the loop was.
    log.error(
        "Cockpit stalled for %.1f s, likely paused by an overloaded server: it got %.1f s of processor time",
        late,
        used,
    )


async def watch(frozen_seconds: float) -> None:
    """Runs on the event loop until cancelled. A thread logs the loop thread's stack when the loop has gone
    `frozen_seconds` without running this task."""
    tick = frozen_seconds / 4
    loop_thread = threading.get_ident()
    # Wall time and the process's processor time at the latest tick, assigned together so the thread reads a pair.
    ticked = (time.monotonic(), time.process_time())
    # The tick whose freeze has been logged. The thread and the loop both log freezes, and each claims the tick
    # under `claiming` first, so every freeze logs once.
    logged = None
    claiming = threading.Lock()
    stop = threading.Event()

    def check() -> None:
        nonlocal logged
        while True:
            last = ticked
            # Wake when the latest tick becomes overdue, so a freeze just past the limit is caught too.
            due = last[0] + frozen_seconds if logged != last else time.monotonic() + tick
            if stop.wait(max(due - time.monotonic(), 0.0)):
                return
            woke = time.monotonic()
            late = woke - last[0]
            if ticked != last or logged == last or late < frozen_seconds:
                continue
            frame = sys._current_frames().get(loop_thread)
            # Only frames and line numbers are taken here. Source files are read after the tick check, so a slow
            # read can't make a good sample look stale.
            frames = None if frame is None else list(traceback.walk_stack(frame))
            used = time.process_time() - last[1]
            # A tick during the sample means the stack may show the recovered loop instead of the blocker; the
            # loop then logs the freeze itself.
            with claiming:
                if ticked != last or stop.is_set():
                    continue
                logged = last
            if frames is None:
                shown = "(the loop thread has no frame)"
            else:
                # walk_stack starts at the innermost frame; the log reads outermost first, like a traceback.
                stack = traceback.StackSummary.extract(frames)
                stack.reverse()
                shown = "".join(stack.format()).rstrip()
            # This thread wakes on a timer. Waking well past it while the process used little processor time
            # means the machine most likely ran none of the process. A native call that blocks while holding
            # the interpreter lock looks the same, hence "likely".
            if woke - due >= frozen_seconds / 2 and used < late / 4:
                log_stall(late, used)
                log.info("during that stall the loop was at:\n%s", shown)
            else:
                log.error(
                    "event loop frozen for %.1f s, with %.1f s of processor time; it is running:\n%s",
                    late,
                    used,
                    shown,
                )

    threading.Thread(target=check, name="loop-watch", daemon=True).start()
    try:
        while True:
            await asyncio.sleep(tick)
            now = (time.monotonic(), time.process_time())
            with claiming:
                last, ticked = ticked, now
                missed = now[0] - last[0] >= frozen_seconds and logged != last
            if not missed:
                continue
            # The thread never logged this freeze: a whole-process pause let the loop resume first, or the thread
            # lost the race to a tick while sampling. Either way the blocker's stack is gone.
            late = now[0] - last[0]
            used = now[1] - last[1]
            # The thread would most likely have logged a freeze this long had it woken on time, so it most likely
            # woke at least `late - frozen_seconds` late, and the gap is judged as the thread judges a stall.
            if late - frozen_seconds >= frozen_seconds / 2 and used < late / 4:
                log_stall(late, used)
            else:
                log.error(
                    "event loop frozen for %.1f s, with %.1f s of processor time; it ended before the freeze "
                    "check could see what it ran",
                    late,
                    used,
                )
    finally:
        stop.set()
