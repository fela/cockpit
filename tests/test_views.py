from __future__ import annotations

import logging
import os
import signal
import sqlite3
import struct
import time
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from cockpit import config, db, parts, sessions, store, sweep_lists, views, zones
from cockpit.app import create_app
from tests.conftest import ORIGIN, SESSION_A, SESSION_B, make_session
from tests.test_api import put_item, put_step
from tests.test_sessions import assistant, text
from tests.test_spend import transcript
from tests.test_zones import own_setup  # noqa: F401  # A fixture.


def test_spawned_page_reads_match_inline_reads_and_observe_later_changes(world):
    item = put_item(world, sessions=[SESSION_A])
    put_step(world)
    world.cache.sessions = [replace(world.cache.sessions[0], pid=123, job_state="working", tempo="blocked")]
    transcript(sessions.PROJECTS_DIR, SESSION_A, [assistant("answer", text("Pick A or B?"))])
    args = (world.db_path, "user", world.cache.sessions, ["a warning"], world.settings.checkouts_dir, set(), [])
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        # Starting the worker can cross a clock minute, and the state holds minute-resolution times such
        # as local_now. So the worker starts first, and the compared read must match an inline read on one side of it.
        pool.read(*args)
        before = views.read(*args)
        actual = pool.read(*args)
        after = views.read(*args)
        for state in (before.state, actual.state, after.state):
            state.pop("now")
        assert actual in (before, after)
        assert actual.state["waiting_sessions"][0]["last_message"] == "Pick A or B?"

        # The real HTTP route uses the same worker after a write, with fresh database and transcript data.
        app = create_app(world.settings, world.deliverer, world.cache, world.spend_index, world.codex_index, [], pool.read)
        client = TestClient(app, base_url=ORIGIN)
        client.cookies = world.client.cookies
        put_item(world, title="Changed title")
        transcript(sessions.PROJECTS_DIR, SESSION_A, [assistant("next", text("New answer"))])
        response = client.get("/api/state")
        assert response.status_code == 200, response.text
        assert next(row for row in response.json()["items"] if row["id"] == item["id"])["title"] == "Changed title"
        assert response.json()["waiting_sessions"][0]["last_message"] == "New answer"
    finally:
        pool.stop()


def test_the_sweepers_board_read_in_a_worker_matches_the_inline_one(world):
    put_item(world, sessions=[SESSION_A])
    put_step(world)
    args = (world.db_path, world.cache.sessions, datetime.now(UTC))
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        pool.board(*args)  # Starts the worker first, as above, so the reads below sit within one clock minute.
        before = views.board(*args)
        actual = pool.board(*args)
        after = views.board(*args)
        assert actual in (before, after) and actual != []
    finally:
        pool.stop()


SESSION_C = "33333333-3333-4333-8333-333333333333"
SESSION_D = "44444444-4444-4444-8444-444444444444"


def test_the_sweeps_own_read_gives_what_the_full_page_state_gave(world):
    """The sweep's board and the wake poll read `store.sweep_state`; what they read of it equals what they took from
    the full `page_state` before."""
    put_item(world, sessions=[SESSION_A], priority="urgent")
    put_step(world)
    for key, fields in (
        ("note:stalled", {"sessions": [SESSION_B], "priority": "high", "stage": "building"}),
        ("note:waits", {"waiting_on": [{"kind": "agent", "who": SESSION_C}]}),
        ("note:left", {"stage": "planning"}),
        ("note:snoozed", {}),
    ):
        put_item(world, key=key, title=key, **fields)
    snoozed = put_step(world, item_key="note:snoozed", need="define", ask="Which notes go?")["step"]
    world.client.post(f"/api/steps/{snoozed['id']}/snooze", json={"until": "2099-01-01T08:00:00Z"}, headers=world.user())
    added = world.client.post("/api/items/add", json={"text": "Call the bank", "part": None, "pinned": False}, headers=world.user()).json()
    world.client.post(f"/api/items/{added['id']}/images", content=b"GIF89a" + b"\x00" * 8,
                      headers=world.user() | {"content-type": "image/gif"})
    world.cache.sessions = [
        replace(world.cache.sessions[0], pid=123, job_state="working", tempo="blocked"),
        make_session(SESSION_B, pid=None),
        make_session(SESSION_C, pid=456, state="done"),
        make_session(SESSION_D, pid=789, state="done"),
    ]
    now = datetime.now(UTC)
    conn = views._read_only(world.db_path)
    try:
        page = store.page_state(conn, "agent", world.cache.sessions, [], world.settings.checkouts_dir, set())
        own = store.sweep_state(conn, world.cache.sessions, now)
        snoozed_steps = store.sweep_board(conn, now)["snoozed"]
    finally:
        conn.close()
    before = sweep_lists.board_part(page | {"snoozed": snoozed_steps}, now)
    assert before["items"] and before["sessions"] and before["waiting_sessions"] and snoozed_steps
    assert any(item["stalled_since"] for item in page["items"]) and any(item["images"] for item in before["items"])
    assert sweep_lists.board_part(own | {"snoozed": snoozed_steps}, now) == before
    wake_fields = ("id", "title", "priority", "fire_and_forget", "stalled_since", "waiting_on")
    assert [{key: item[key] for key in wake_fields} for item in own["items"]] == [
        {key: item[key] for key in wake_fields} for item in page["items"]
    ]


def test_the_page_looks_up_names_only_for_sessions_it_can_name(world, monkeypatch):
    """Cockpit remembers many removed sessions. The page names one only while an item, a wait, a step or a failed
    message refers to it, or while it is recent, and leaves the rest out of the lookup."""
    now = datetime.now(UTC)
    ids = {name: f"{number:08d}-0000-4000-8000-000000000000" for number, name in enumerate(
        ("held", "waited", "asked", "failed", "sent", "recent", "present", "forgotten"), start=1)}
    old = {name: replace(make_session(session_id, pid=None), name=f"the {name} one", removed_at="2026-01-15T10:00:00Z")
           for name, session_id in ids.items()}
    listing = [session for session in old.values() if session.session_id not in (ids["recent"], ids["present"])]
    listing.append(replace(old["recent"], updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ")))
    listing.append(replace(old["present"], removed_at=""))
    put_item(world, sessions=[ids["held"]])
    put_step(world)
    put_item(world, key="note:waits", title="Waits", waiting_on=[{"kind": "agent", "who": ids["waited"]}])
    conn = db.connect(world.db_path)
    try:
        with db.transaction(conn):
            conn.execute("UPDATE steps SET session_id = ?", (ids["asked"],))
            for name, state in (("failed", "failed"), ("sent", "sent")):
                target = {"item_id": None, "step_id": None, "session_id": None, "new_cwd": str(world.checkout)}
                message = store.create_message(conn, "user", "Hello", target, world.checkout.parent)
                conn.execute("UPDATE messages SET session_id = ?, new_cwd = NULL, state = ?, detail = 'no' WHERE id = ?",
                             (ids[name], state, message["id"]))
    finally:
        conn.close()
    looked_up = []
    whole = store.shown_session_names
    monkeypatch.setattr(store, "shown_session_names", lambda conn, sessions: (
        looked_up.append({session.session_id for session in sessions}) or whole(conn, sessions)))
    conn = views._read_only(world.db_path)
    try:
        store.page_state(conn, "user", listing, [], world.settings.checkouts_dir, set())
        store.sweep_state(conn, listing, now)
    finally:
        conn.close()
    named = {ids[name] for name in ("held", "waited", "asked", "recent", "present")}
    assert looked_up == [named | {ids["failed"]}, named]


def test_a_task_reopened_during_a_read_leaves_the_read_whole(world, monkeypatch):
    """The removed session a task was handed over from is listed while the task is open. A task that reopens after the
    names are looked up shows its session from the next read on."""
    source = replace(make_session(SESSION_C, pid=None), name="the source", removed_at="2026-01-15T10:00:00Z")
    item = put_item(world, sessions=[SESSION_C])
    conn = db.connect(world.db_path)
    whole = store.shown_session_names

    def then_reopen(reader, sessions):
        names = whole(reader, sessions)
        conn.execute("UPDATE items SET archived = 0 WHERE id = ?", (item["id"],))
        return names

    monkeypatch.setattr(store, "shown_session_names", then_reopen)
    reader = views._read_only(world.db_path)
    try:
        with db.transaction(conn):
            target = {"item_id": item["id"], "step_id": None, "session_id": None, "new_cwd": str(world.checkout)}
            message = store.create_message(conn, "user", "Go on", target, world.checkout.parent)
            conn.execute("INSERT INTO session_handovers VALUES (?, NULL, ?, ?)", (SESSION_C, message["id"], db.now_iso()))
        for read in (
            lambda: store.page_state(reader, "user", [source], [], world.settings.checkouts_dir, set()),
            lambda: store.sweep_state(reader, [source], datetime.now(UTC)),
        ):
            conn.execute("UPDATE items SET archived = 1 WHERE id = ?", (item["id"],))
            assert read()["sessions"] == []
            assert [session["name"] for session in read()["sessions"]] == [whole(reader, [source])[SESSION_C]]
    finally:
        reader.close()
        conn.close()


def test_warm_up_starts_both_workers_with_a_build_and_logs_a_failure(world, tmp_path, caplog):
    put_item(world, sessions=[SESSION_A])
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        for future in pool.warm(world.db_path, world.settings.checkouts_dir, []):
            assert future.result(timeout=60).state["items"]
        assert len(pool.executor._processes) == 2
    finally:
        pool.stop()
    failing = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    with caplog.at_level(logging.ERROR, logger="cockpit.views"):
        try:
            for future in failing.warm(tmp_path / "missing.db", world.settings.checkouts_dir, []):
                with pytest.raises(sqlite3.OperationalError):
                    future.result(timeout=60)
        finally:
            failing.stop()
    assert [record.getMessage() for record in caplog.records if record.name == "cockpit.views"] == [
        "warming a page worker failed"
    ] * 2


def test_worker_loss_surfaces_and_the_pool_can_still_stop(world):
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        worker_pid = pool.executor.submit(os.getpid).result(timeout=10)
        assert worker_pid != os.getpid()
        os.kill(worker_pid, signal.SIGKILL)
        with pytest.raises(BrokenProcessPool):
            pool.read(world.db_path, "user", [], [], world.settings.checkouts_dir, set(), [])
    finally:
        pool.stop()


def test_read_only_worker_failure_reaches_the_caller(world, tmp_path):
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        with pytest.raises(sqlite3.OperationalError, match="unable to open database"):
            pool.read(tmp_path / "missing.db", "user", [], [], world.settings.checkouts_dir, set(), [])
        assert not (tmp_path / "missing.db").exists()
    finally:
        pool.stop()


def test_a_worker_log_reaches_the_server_log(world, caplog):
    put_item(world, sessions=[SESSION_A])
    folder = sessions.PROJECTS_DIR / "-loop"
    folder.mkdir(parents=True, exist_ok=True)
    loop = folder / f"{SESSION_A}.jsonl"
    loop.symlink_to(loop)  # Reading its size fails with "too many levels of symbolic links", which sessions logs.
    listing = [replace(world.cache.sessions[0], pid=123, job_state="working")]
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    with caplog.at_level(logging.ERROR, logger="cockpit.sessions"):
        try:
            pool.read(world.db_path, "user", listing, [], world.settings.checkouts_dir, set(), [])
        finally:
            pool.stop()  # Also waits for the server to log what the workers sent.
    assert [(r.name, r.levelno) for r in caplog.records if "could not read the transcript" in r.getMessage()] == [
        ("cockpit.sessions", logging.ERROR),
    ]

def test_a_new_time_zone_reaches_running_workers(world, own_setup):  # noqa: F811
    args = (world.db_path, "user", [], [], world.settings.checkouts_dir, set(), [])
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        # Both workers start and read the setup before the change.
        for future in [pool.executor.submit(views._read_in_worker, *args) for _ in range(4)]:
            assert future.result(timeout=30).state["local_now"].endswith("Etc/GMT-7")
        conn = db.connect(world.db_path)
        try:
            zones.put(conn, own_setup, "Asia/Tokyo", datetime.now(UTC))
        finally:
            conn.close()
        for _ in range(4):
            assert pool.read(*args).state["local_now"].endswith("Asia/Tokyo")
    finally:
        pool.stop()


def test_a_worker_killed_while_logging_cannot_hold_the_server_stop(world, caplog):
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    pool.read(world.db_path, "user", [], [], world.settings.checkouts_dir, set(), [])
    records = pool.server_log.records
    # What a worker killed mid-write leaves: the queue's write lock held, and a record's length with no record.
    records._wlock.acquire()
    os.write(records._writer.fileno(), struct.pack("!i", 100))
    started = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="cockpit.views"):
        pool.stop()
    assert time.monotonic() - started < views.STOP_SECONDS + 5
    assert "page worker logs were still arriving" in caplog.text


def test_a_page_read_timeout_leaves_later_reads_working(world, monkeypatch):
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    args = (world.db_path, "user", [], [], world.settings.checkouts_dir, set(), [])
    try:
        # Keep both workers busy so this request runs out of time waiting for its turn.
        busy = [pool.executor.submit(time.sleep, 0.25) for _ in range(2)]
        with monkeypatch.context() as changed:
            changed.setattr(views, "READ_SECONDS", 0.01)
            with pytest.raises(views.ReadTimeout, match="longer than 0.01 seconds"):
                pool.read(*args)
        for future in busy:
            future.result(timeout=10)
        assert pool.read(*args).state["items"] == []
    finally:
        pool.stop()


def test_a_timeout_error_from_worker_code_keeps_its_original_cause(world, monkeypatch):
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    failed = Future()
    failure = TimeoutError("transcript read failed")
    failed.set_exception(failure)
    monkeypatch.setattr(pool.executor, "submit", lambda *args: failed)
    try:
        with pytest.raises(TimeoutError) as caught:
            pool.read(world.db_path, "user", [], [], world.settings.checkouts_dir, set(), [])
        assert caught.value is failure
    finally:
        pool.stop()


def test_a_page_read_timeout_returns_retryable_service_unavailable_and_logs(world, caplog):
    reads = []

    def read(*args):
        reads.append(args)
        if len(reads) == 1:
            raise views.ReadTimeout("building the page took longer than 30 seconds; try again")
        return views.read(*args)

    app = create_app(world.settings, world.deliverer, world.cache, world.spend_index, world.codex_index, [], read)
    with TestClient(app, base_url=ORIGIN) as client:
        # The timeout handler leaves the route's sign-in requirement in place.
        assert client.get("/api/state").status_code == 401
        assert reads == []
        client.cookies = world.client.cookies
        with caplog.at_level(logging.ERROR, logger="cockpit.app"):
            response = client.get("/api/state")
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "1"
        assert "longer than 30 seconds" in response.json()["detail"]
        assert "page state read timed out" in caplog.text
        assert client.get("/api/state").status_code == 200
