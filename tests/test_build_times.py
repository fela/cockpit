import logging

import pytest

from cockpit import build_times


def test_the_hourly_line_gives_every_builds_median_and_each_phase(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(build_times.time, "monotonic", lambda: clock[0])
    hourly = build_times.Hourly()
    caplog.set_level(logging.INFO, logger="cockpit.build_times")
    for elapsed in (100, 200, 700):
        hourly.add(elapsed, [("usage", elapsed // 2), ("spend", 10)])
    assert not caplog.records
    clock[0] += build_times.HOUR_SECONDS
    hourly.add(300, [("usage", 150), ("spend", 30)])
    assert caplog.messages == [
        "state builds over the last 60 minutes: 4 builds, 1 of 500 ms or more; "
        "total median 250, 90th 700, max 700 ms; usage median 125, 90th 350, max 350 ms; "
        "spend median 10, 90th 30, max 30 ms"
    ]
    clock[0] += 1
    hourly.add(100, [("usage", 50)])
    assert len(caplog.records) == 1


def test_a_stopping_server_logs_the_builds_of_its_unfinished_hour(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(build_times.time, "monotonic", lambda: clock[0])
    hourly = build_times.Hourly()
    caplog.set_level(logging.INFO, logger="cockpit.build_times")
    clock[0] += 12 * 60
    hourly.add(120, [("usage", 40)])
    hourly.flush()
    assert caplog.messages == [
        "state builds over the last 12 minutes: 1 build, 0 of 500 ms or more; "
        "total median 120, 90th 120, max 120 ms; usage median 40, 90th 40, max 40 ms"
    ]
    hourly.flush()
    assert len(caplog.records) == 1


def test_a_server_stopping_within_a_minute_names_the_seconds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(build_times.time, "monotonic", lambda: clock[0])
    hourly = build_times.Hourly()
    caplog.set_level(logging.INFO, logger="cockpit.build_times")
    clock[0] += 25
    hourly.add(120, [("usage", 40)])
    hourly.flush()
    assert caplog.messages[0].startswith("state builds over the last 25 seconds: 1 build")
