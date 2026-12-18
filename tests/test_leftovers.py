from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cockpit import db, leftovers
from cockpit.leftovers import Program
from tests.conftest import ORIGIN, SESSION_A, SESSION_B, World, make_session
from tests.test_api import run_sql

ITEM = "gh:example-org/app#10"
OTHER = "gh:example-org/app#11"


def _hold(world: World, key: str, session_id: str, stage: str) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": key, "title": key}, headers=world.agent())
    run_sql(world, "UPDATE items SET sessions = ?, stage = ? WHERE key = ?", (json.dumps([session_id]), stage, key))


def _finished(world: World, session_ids: set[str]) -> set[str]:
    conn = db.connect(world.db_path)
    try:
        return leftovers.finished(conn, world.cache.sessions, session_ids)
    finally:
        conn.close()


def test_a_stopped_session_counts_once_every_item_it_belongs_to_is_closed(world: World) -> None:
    world.cache.sessions = [make_session(SESSION_A, pid=None), make_session(SESSION_B, pid=4242)]
    _hold(world, ITEM, SESSION_A, "done")
    _hold(world, OTHER, SESSION_A, "building")
    assert _finished(world, {SESSION_A}) == set()  # its open item may still use the preview
    run_sql(world, "UPDATE items SET archived = 1 WHERE key = ?", (OTHER,))
    assert _finished(world, {SESSION_A}) == {SESSION_A}
    run_sql(world, "UPDATE items SET sessions = ? WHERE key = ?", (json.dumps([SESSION_A, SESSION_B]), ITEM))
    assert _finished(world, {SESSION_B}) == set()  # its process still runs
    # A session no item holds, or one the listing lacks, is not Cockpit's to judge.
    run_sql(world, "UPDATE items SET sessions = '[]'")
    assert _finished(world, {SESSION_A, "33333333-3333-4333-8333-333333333333"}) == set()


def test_a_session_an_open_step_still_targets_keeps_its_programs(world: World) -> None:
    """A step can target a session its item does not list, so a finished item's session may still serve an open one."""
    world.cache.sessions = [make_session(SESSION_A, pid=None)]
    _hold(world, ITEM, SESSION_A, "done")
    _hold(world, OTHER, SESSION_B, "building")
    run_sql(
        world,
        "INSERT INTO steps (item_id, need, ask, session_id, created_at, updated_at, updated_by)"
        " SELECT id, 'review', 'Look at the preview?', ?, created_at, updated_at, 'test' FROM items WHERE key = ?",
        (SESSION_A, OTHER),
    )
    assert _finished(world, {SESSION_A}) == set()
    run_sql(world, "UPDATE steps SET status = 'done'")
    assert _finished(world, {SESSION_A}) == {SESSION_A}


def test_only_programs_no_running_agent_started_are_left_behind() -> None:
    programs = {
        1: Program(1, 0, "", host=False),  # the user's service manager, which takes detached programs in
        10: Program(10, 1, SESSION_A, host=False),  # a server the session detached
        11: Program(11, 10, SESSION_A, host=False),  # a worker that server started
        20: Program(20, 1, SESSION_A, host=True),  # another session started from it, which inherited the id
        21: Program(21, 20, SESSION_A, host=False),  # that session's MCP server
        30: Program(30, 1, SESSION_A, host=False),  # Cockpit itself, started from the session
        31: Program(31, 30, SESSION_A, host=False),
        40: Program(40, 1, SESSION_B, host=False),  # a session whose task is open
    }
    assert leftovers.left_by(programs, {SESSION_A}, own_pid=30) == {SESSION_A: [10, 11]}


def _fake_program(proc: Path, pid: int, ppid: int, comm: str, cmd: list[str], session_id: str) -> None:
    entry = proc / str(pid)
    entry.mkdir()
    (entry / "stat").write_text(f"{pid} ({comm}) S {ppid} " + " ".join(["0"] * 40))
    (entry / "cmdline").write_bytes(b"\0".join(word.encode() for word in cmd) + b"\0")
    (entry / "environ").write_bytes(f"HOME=/home/u\0CLAUDE_CODE_SESSION_ID={session_id}\0".encode())


def test_tmux_and_screen_servers_and_their_panes_stay(tmp_path: Path) -> None:
    """A tmux or screen server a Claude command started carries the session's id, as does every pane in it."""
    _fake_program(tmp_path, 1, 0, "systemd", ["/lib/systemd/systemd", "--user"], "")
    _fake_program(tmp_path, 10, 1, "tmux: server", ["tmux", "new-session", "-d", "-s", "main"], SESSION_A)
    _fake_program(tmp_path, 11, 10, "bash", ["-bash"], SESSION_A)
    _fake_program(tmp_path, 12, 11, "python3", ["python3", "server.py"], SESSION_A)
    _fake_program(tmp_path, 20, 1, "screen", ["SCREEN", "-dmS", "work"], SESSION_A)
    _fake_program(tmp_path, 21, 20, "bash", ["/bin/bash"], SESSION_A)
    _fake_program(tmp_path, 22, 1, "screen", ["/usr/bin/SCREEN"], SESSION_A)  # started by its path
    _fake_program(tmp_path, 23, 22, "bash", ["/bin/bash"], SESSION_A)
    _fake_program(tmp_path, 24, 1, "screen", ["SCREEN"], SESSION_A)
    (tmp_path / "24" / "environ").chmod(0)  # set-group-id, so its owner cannot read its environment
    _fake_program(tmp_path, 25, 24, "bash", ["/bin/bash"], SESSION_A)
    _fake_program(tmp_path, 26, 1, "screen-4.9.1", ["/usr/bin/SCREEN-4.9.1", "-dmS", "w"], SESSION_A)  # by its version
    _fake_program(tmp_path, 27, 26, "bash", ["/bin/bash"], SESSION_A)
    _fake_program(tmp_path, 30, 1, "node", ["node", "server.js"], SESSION_A)  # a preview server it detached
    _fake_program(tmp_path, 31, 1, "SCREENSHOT", ["SCREENSHOT"], SESSION_A)  # only starts like screen's server
    programs = leftovers.scan(tmp_path, os.getuid())
    left = leftovers.left_by(programs, {SESSION_A}, own_pid=os.getpid())
    assert left.keys() == {SESSION_A} and sorted(left[SESSION_A]) == [30, 31]


@pytest.mark.skipif(
    shutil.which("tmux") is None or not Path("/proc/self/environ").exists(), reason="needs tmux and Linux's /proc"
)
def test_a_real_tmux_server_a_session_started_stays() -> None:
    socket = f"cockpit-test-{uuid.uuid4().hex[:12]}"  # its own server, never the user's default one
    env = {**os.environ, "CLAUDE_CODE_SESSION_ID": SESSION_A}
    env.pop("TMUX", None)
    try:
        subprocess.run(
            ["tmux", "-f", "/dev/null", "-L", socket, "new-session", "-d", "sleep 300"], env=env, check=True, timeout=10
        )
        server, pane = map(int, subprocess.run(
            ["tmux", "-L", socket, "display-message", "-p", "#{pid} #{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.split())
        programs = leftovers.scan(Path("/proc"), os.getuid())
        assert programs[server].host and programs[server].session == SESSION_A
        assert programs[pane].ppid == server and programs[pane].session == SESSION_A
        left = leftovers.left_by(programs, {SESSION_A}, own_pid=os.getpid()).get(SESSION_A, [])
        assert server not in left and pane not in left
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-server"], check=False, timeout=10)


@pytest.fixture
def detached() -> Iterator[Callable[[str], int]]:
    """Starts `sleep` from a shell that exits at once, as `nohup … &` from a Bash call does; yields each one's pid."""
    pids: list[int] = []

    def start(session_id: str) -> int:
        out = subprocess.run(
            ["sh", "-c", "sleep 300 >/dev/null 2>&1 & echo $!"], env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id},
            capture_output=True, text=True, check=True,
        )
        pids.append(int(out.stdout))
        return pids[-1]

    yield start
    for pid in pids:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def _running(pid: int) -> bool:
    try:
        return (Path("/proc") / str(pid) / "stat").read_text().split(") ")[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads Linux's /proc")
def test_a_finished_session_s_detached_server_is_stopped_and_an_open_one_s_kept(world: World, detached: Callable[[str], int]) -> None:
    world.cache.sessions = [make_session(SESSION_A, pid=None), make_session(SESSION_B, pid=None)]
    _hold(world, ITEM, SESSION_A, "done")
    _hold(world, OTHER, SESSION_B, "building")
    server, kept = detached(SESSION_A), detached(SESSION_B)
    conn = db.connect(world.db_path)
    try:
        left = leftovers.due(conn, world.cache.sessions, Path("/proc"))
    finally:
        conn.close()
    assert left == {SESSION_A: [server]}
    leftovers.stop(left, Path("/proc"))
    deadline = time.monotonic() + 5
    while _running(server) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _running(server) and _running(kept)


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads Linux's /proc")
def test_a_reused_pid_is_left_alone(detached: Callable[[str], int]) -> None:
    other = detached(SESSION_B)
    leftovers.stop({SESSION_A: [other]}, Path("/proc"))  # the pid now runs a program of another session
    assert _running(other)


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads Linux's /proc")
def test_an_id_that_only_starts_with_the_session_s_is_left_alone(detached: Callable[[str], int]) -> None:
    other = detached(SESSION_A + "0")
    leftovers.stop({SESSION_A: [other]}, Path("/proc"))
    assert _running(other)
