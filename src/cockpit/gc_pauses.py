"""Keeps the server's full garbage collections short, and counts how long they pause it.

Python's full collection walks every object the collector tracks, while every thread waits. The usage indexes can hold
a great many long-lived objects, so a full collection can pause the server long enough to land in whichever page
build is running."""

from __future__ import annotations

import gc
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

# Time spent in finished full collections, and when the running one started; one tuple, so a reader in another
# thread never sees the two halves of different updates.
_collections: tuple[float, float | None] = (0.0, None)


def freeze(what: str) -> None:
    """Collect once, then leave every object alive now out of later collections. Call when the server has just
    loaded a large set of objects that live as long as it does."""
    started = time.perf_counter()
    gc.collect()
    gc.freeze()
    log.info(
        "garbage collection now skips %s objects, after %s; took %d ms",
        gc.get_freeze_count(), what, (time.perf_counter() - started) * 1000,
    )


def watch() -> None:
    gc.callbacks.append(_time)


def paused_ms() -> float:
    """Milliseconds the server has spent in full collections since `watch`, the running one included; the difference
    across a page build is the part of it that the collector took."""
    finished, started = _collections
    return finished if started is None else finished + (time.perf_counter() - started) * 1000


def _time(phase: str, info: dict[str, Any]) -> None:
    # A collection runs wherever an allocation triggers it, perhaps inside a logging handler, so this only counts.
    global _collections
    if info["generation"] != 2:
        return
    finished, started = _collections
    if phase == "start":
        _collections = (finished, time.perf_counter())
    elif started is not None:
        _collections = (finished + (time.perf_counter() - started) * 1000, None)
