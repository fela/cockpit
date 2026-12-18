import gc

import pytest

from cockpit import gc_pauses


def test_freeze_leaves_live_objects_out_of_full_collections():
    held = [[n] for n in range(10_000)]
    try:
        gc_pauses.freeze("a test's objects")
        assert gc.get_freeze_count() >= len(held)
    finally:
        gc.unfreeze()


def test_full_collections_add_to_the_paused_time():
    gc_pauses.watch()
    try:
        before = gc_pauses.paused_ms()
        gc.collect(1)
        assert gc_pauses.paused_ms() == before
        gc.collect()
        assert gc_pauses.paused_ms() > before
    finally:
        gc.callbacks.remove(gc_pauses._time)


def test_a_collection_still_running_counts_toward_the_paused_time(monkeypatch):
    clock = iter([10.0, 10.2, 10.3])
    monkeypatch.setattr(gc_pauses.time, "perf_counter", lambda: next(clock))
    monkeypatch.setattr(gc_pauses, "_collections", (5.0, None))
    gc_pauses._time("start", {"generation": 2})
    assert gc_pauses.paused_ms() == pytest.approx(205.0)
    gc_pauses._time("stop", {"generation": 2})
    assert gc_pauses.paused_ms() == pytest.approx(305.0)
