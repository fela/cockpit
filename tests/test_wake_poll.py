"""The wake poll (server.wake_sweeper_forever) sends what it found due even when a later part of the poll fails, and
the background polls log what a loaded host cut short as a warning."""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from cockpit import config, db, delivery, history, moves, server, sessions, store, views
from tests.conftest import World, make_session


class Stop(BaseException):
    """Ends the poll's endless loop after one round."""


class OneRound(threading.Event):
    """A stop that begins as the poll's first round ends and it waits for the next."""

    def wait(self, timeout: float | None = None) -> bool:
        self.set()
        return True


class Recorder:
    """A deliverer that runs a counted thread's work when started, so the test sees what the poll dispatched."""

    def __init__(self) -> None:
        self.sent: list[int] = []
        self.started: list[str] = []

    def send(self, message_id: int) -> None:
        self.sent.append(message_id)

    def start(self, name: str, target: Any, *args: Any) -> None:
        self.started.append(name)
        target(*args)

    def lookup(self, session_id: str) -> None:
        return None

    def places_due(self, conn: Any, listed: Any) -> list[int]:
        return []

    def end_settled_waits(self, conn: Any) -> None:
        pass


def test_messages_found_due_go_out_when_a_later_part_of_the_poll_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Take back wait that ended is cleared in its own commit; were its send dropped with the poll, nothing would
    send the message again until a restart failed it."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    monkeypatch.setattr(delivery, "take_back_due", lambda conn, now: [42])

    def broken(conn: Any) -> None:
        raise RuntimeError("release failed")

    monkeypatch.setattr(store, "release_held", broken)
    recorder = Recorder()
    server.wake_sweeper_forever(recorder, world.cache, world.spend_index, views.board, OneRound())  # ty: ignore[invalid-argument-type]
    assert recorder.sent == [42] and recorder.started == ["send-42"]


def test_a_failed_claude_listing_holds_back_no_codex_threads_waiting_message(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex thread is in no Claude listing, so a failed one says nothing about it: its message that waited for the
    turn to end goes. A Codex thread whose turn still runs keeps its message, and a Claude session's waits, as it may
    run on the failed account."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    resting = replace(make_session("codex-1", pid=7, state="done", account=""), provider="codex")
    working = replace(make_session("codex-2", pid=7, state="working", account=""), provider="codex", status="busy")
    monkeypatch.setattr(
        world.cache, "snapshot", lambda wait: sessions.Listing([resting, working], [], [], frozenset({"work"}), db.now_iso())
    )
    waits_since = datetime.now(UTC).isoformat()
    conn = db.connect(world.db_path)
    try:
        with db.transaction(conn):
            for thread in ("codex-1", "codex-2"):
                conn.execute("INSERT INTO codex_threads (session_id, name, cwd, updated_at) VALUES (?, 'c', '/tmp', ?)",
                             (thread, "2026-01-30T16:00:00Z"))
            ids = [conn.execute(
                "INSERT INTO messages (author, text, session_id, state, as_prompt, waits_since, created_at)"
                " VALUES ('user', 'Go on', ?, 'queued', 1, ?, ?)",
                (session_id, waits_since, waits_since),
            ).lastrowid for session_id in ("codex-1", "codex-2", "claude-1")]
    finally:
        conn.close()

    recorder = Recorder()
    server.wake_sweeper_forever(recorder, world.cache, world.spend_index, views.board, OneRound())  # ty: ignore[invalid-argument-type]
    assert recorder.sent == [ids[0]]


def test_a_waiting_move_counts_as_a_delivery_under_way(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A move queues its message to the session before it sends it; a restart between the two failed the message
    at the next start, unless the stop waits for the move too (SPEC MSG-5)."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    waiting = {"session_id": "s-1", "account": "work", "actor": "user", "asked_at": "2026-01-30T16:00:00Z"}
    monkeypatch.setattr(moves, "waits_due", lambda listed, db_path: [waiting])
    moved: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "move_waiting", lambda deliverer, session_cache, due: moved.append(due))

    recorder = Recorder()
    server.wake_sweeper_forever(recorder, world.cache, world.spend_index, views.board, OneRound())  # ty: ignore[invalid-argument-type]
    assert moved == [waiting] and "move-s-1" in recorder.started


def test_the_sweepers_message_goes_out_on_its_own_thread(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A resume's send lasts until its prompt is in the transcript, which has taken up to 95 s; sent from the poll
    itself, it held up every other session's waiting messages for that long."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    monkeypatch.setattr(server.sweeper, "pause_once", lambda conn, cwd, exists: 7)

    recorder = Recorder()
    server.wake_sweeper_forever(recorder, world.cache, world.spend_index, views.board, OneRound())  # ty: ignore[invalid-argument-type]
    assert recorder.sent == [7] and recorder.started == ["send-7"]


def test_the_stall_check_reads_the_board_through_the_given_reader(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Built in the server process, the board held its interpreter lock for a noticeable time every poll,
    which page refreshes waited out; the server passes the page worker's reader instead."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    reads: list[tuple[Any, list[str]]] = []
    noted: list[list[dict[str, Any]]] = []

    def read_board(db_path: Any, listing: list[sessions.Session], now: Any) -> list[dict[str, Any]]:
        reads.append((db_path, [s.session_id for s in listing]))
        return [{"id": 1}]

    monkeypatch.setattr(server.sweeper, "note_stalls", lambda conn, board: noted.append(board))
    monkeypatch.setattr(server.sweeper, "stall_wakes", lambda conn, board, checkouts, now: [])
    server.wake_sweeper_forever(Recorder(), world.cache, world.spend_index, read_board, OneRound())  # ty: ignore[invalid-argument-type]
    assert reads == [(world.db_path, [s.session_id for s in world.cache.sessions])] and noted == [[{"id": 1}]]


def test_a_poll_under_way_when_cockpit_begins_to_stop_starts_no_sweep(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop cuts off a sweep started after it began, and the next start fails its message; the first poll after
    the restart starts it instead. The messages the poll already found due still go out, and the poll ends."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)
    monkeypatch.setattr(delivery, "take_back_due", lambda conn, now: [42])
    monkeypatch.setattr(server.sweeper, "pause_once", lambda conn, cwd, exists: 7)
    stopping = threading.Event()
    monkeypatch.setattr(store, "release_held", lambda conn: stopping.set())
    recorder = Recorder()
    server.wake_sweeper_forever(recorder, world.cache, world.spend_index, views.board, stopping)  # ty: ignore[invalid-argument-type]
    assert recorder.sent == [42] and recorder.started == ["send-42"]


@pytest.mark.parametrize("poll", ["wakes", "schedules"])
def test_a_poll_between_rounds_ends_as_soon_as_cockpit_begins_to_stop(
    world: World, monkeypatch: pytest.MonkeyPatch, poll: str
) -> None:
    """The stop waits for the polls before it waits for the deliveries, so a poll ends at once instead of sleeping
    out its 60 s or 600 s between rounds."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    rounds = threading.Semaphore(0)

    def check_once(*args: Any) -> list[int]:
        rounds.release()
        return []

    module = {"wakes": server.wakes, "schedules": server.schedules}[poll]
    monkeypatch.setattr(module, "check_once", check_once)
    forever = {"wakes": server.check_wakes_forever, "schedules": server.check_schedules_forever}[poll]
    stopping = threading.Event()
    thread = threading.Thread(target=forever, args=(Recorder(), stopping))
    thread.start()
    assert rounds.acquire(timeout=5)
    stopping.set()
    thread.join(5)
    assert not thread.is_alive() and not rounds.acquire(blocking=False)


def a_poll_that_logs(world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, deliverer: Any) -> list:
    """The (level, words before the colon) of what one wake poll logged."""
    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(server, "finish_withdrawals", lambda: None)
    monkeypatch.setattr(server, "launch_briefing_once", lambda deliverer: None)
    monkeypatch.setattr(server, "launch_projects_tidy_once", lambda deliverer: None)

    server.wake_sweeper_forever(deliverer, world.cache, world.spend_index, views.board, OneRound())
    return [(r.levelno, r.message.split(":")[0]) for r in caplog.records if r.name == "cockpit.server"]


@pytest.mark.parametrize(
    ("failure", "logged"),
    [
        (sqlite3.OperationalError("database is locked"), (logging.WARNING, "waking the sweeper stopped short")),
        (sqlite3.OperationalError("disk I/O error"), (logging.ERROR, "waking the sweeper failed")),
    ],
)
def test_a_poll_a_locked_database_cut_short_is_a_warning(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception, logged: tuple
) -> None:
    """A locked database fails requests with a 503 that is logged; the next poll tries again. A broken one is an
    error."""

    def broken(conn: Any) -> None:
        raise failure

    monkeypatch.setattr(store, "release_held", broken)
    assert a_poll_that_logs(world, monkeypatch, caplog, Recorder()) == [logged]


def test_a_sweep_launch_a_timed_out_session_listing_cut_short_is_a_warning(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sweep launch asks whether its session still runs; list_sessions logged the listing that timed out."""

    class TimedOut(Recorder):
        def lookup(self, session_id: str) -> None:
            raise sessions.LookupFailed("Listing the work account's Claude sessions failed: timed out after 30 seconds")

    def pause_once(conn: Any, cwd: Any, exists: Any) -> None:
        exists("the sweeper's session")

    monkeypatch.setattr(server.sweeper, "pause_once", pause_once)
    logged = a_poll_that_logs(world, monkeypatch, caplog, TimedOut())
    assert [each for each in logged if each[1].startswith("starting a sweep")] == [
        (logging.WARNING, "starting a sweep stopped short")
    ]


@pytest.mark.parametrize(
    ("failure", "level"),
    [(sqlite3.OperationalError("database is locked"), logging.WARNING), (OSError("no such folder"), logging.ERROR)],
)
def test_a_turn_read_a_locked_database_cut_short_is_a_warning(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception, level: int
) -> None:
    monkeypatch.setattr(config, "DB_PATH", world.db_path)

    def broken(conn: Any) -> int:
        raise failure

    def sleep(seconds: float) -> None:
        raise Stop

    monkeypatch.setattr(history, "read_all_turns", broken)
    monkeypatch.setattr(server.time, "sleep", sleep)
    with pytest.raises(Stop):
        server.read_turns_forever()
    assert [r.levelno for r in caplog.records if r.name == "cockpit.server"] == [level]
