"""Exercise the process boundary with a local fake app-server; no model calls."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cockpit import codex_worker, config, db
from cockpit.app import create_app
from cockpit.codex_agent import CodexAgent, CodexError, ProviderSessions, WorkerRetired
from cockpit.codex_worker import WorkerClient, launch, socket_path
from cockpit.views import read as read_view
from tests.conftest import SESSION_B
from tests.test_api import put_item

FAKE = '''#!/usr/bin/env python3
import json, sys
from pathlib import Path
sid = "22222222-2222-4222-8222-222222222222"
def emit(message):
    print(json.dumps(message), flush=True)
start_id = None
for line in sys.stdin:
    m = json.loads(line)
    method = m.get("method")
    if method == "thread/start":
        cwd = Path(m["params"]["cwd"])
        result = {"thread": {"id": sid}}
    elif method == "turn/start":
        with (cwd / "executed").open("a") as f:
            f.write("once\\n")
        start_id = m["id"]
        emit({"method": "turn/started", "params": {"threadId": sid, "turn": {"id": "turn1"}}})
        emit({"id": "original-request", "method": "item/commandExecution/requestApproval",
              "params": {"threadId": sid, "turnId": "turn1", "command": "echo approved"}})
        continue
    elif "result" in m:
        assert m["id"] == "original-request", m
        (cwd / "answer").write_text(json.dumps(m))
        emit({"id": start_id, "result": {"turn": {"id": "turn1"}}})
        emit({"method": "item/completed", "params": {"threadId": sid,
              "item": {"id": "reply", "type": "agentMessage", "text": "Finished after restart"}}})
        emit({"method": "turn/completed", "params": {"threadId": sid,
              "turn": {"id": "turn1", "status": "completed"}}})
        continue
    elif method == "initialized":
        continue
    else:
        result = {}
    emit({"id": m["id"], "result": result})
'''


SRC = Path(__file__).resolve().parents[1] / "src"


def start_worker_process(db_path: Path, command: str, installed: Path, stderr=subprocess.DEVNULL) -> subprocess.Popen:
    """The worker as launch() runs it, but from the source tree and with the tests' setup file; `installed` stands for
    the deployed package."""
    bootstrap = ("import runpy,sys; from pathlib import Path; from cockpit import config; "
                 "config.SETUP_PATH = Path(sys.argv.pop(1)); runpy.run_module('cockpit.codex_worker',run_name='__main__')")
    return subprocess.Popen(
        [sys.executable, "-c", bootstrap, str(config.SETUP_PATH), str(db_path), command, str(installed)],
        env={**os.environ, "PYTHONPATH": str(SRC)}, stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True)


def wait_until(check):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("timed out waiting for worker")


@pytest.fixture
def worker(world, monkeypatch):
    command = world.checkout / "fake-codex"
    command.write_text(FAKE)
    command.chmod(0o700)
    processes = []

    def start_worker(db_path, command):
        processes.append(start_worker_process(db_path, command, SRC / "cockpit", stderr=subprocess.PIPE))

    monkeypatch.setattr("cockpit.codex_worker.launch", start_worker)
    client = WorkerClient(world.db_path, str(command))
    # Start via the real client's lazy connection path.
    assert client.sessions() == []
    try:
        yield client, processes
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=5)
            process.stderr.close()


def test_active_turn_and_original_request_survive_web_process_loss(world, worker):
    client, processes = worker
    # Send without retaining the caller, as when a web process dies waiting for
    # turn/start's response. The worker continues execution and keeps the request.
    caller = subprocess.Popen([sys.executable, "-c", '''
import sys
from pathlib import Path
from cockpit.codex_worker import WorkerClient
WorkerClient(Path(sys.argv[1]), sys.argv[2]).start(Path(sys.argv[3]), "test", "do work", "gpt-6.2-sol", "high", "standard")
''', str(world.db_path), client.command, str(world.checkout)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})
    try:
        original = wait_until(client.requests)[0]
        caller.kill()
        caller.wait(timeout=5)
        # A new web app and client must not mark the worker's turn interrupted.
        reconnected = WorkerClient(world.db_path, client.command)
        world.deliverer.codex = reconnected
        create_app(world.settings, world.deliverer, ProviderSessions(None, reconnected), world.spend_index, world.codex_index, [], read_view)
        assert reconnected.requests() == [original]
        assert reconnected.lookup(SESSION_B).state == "blocked"
        assert reconnected.lookup(SESSION_B).pid == client.lookup(SESSION_B).pid
        assert len(processes) == 1
        reconnected.answer(original["id"], {"decision": "accept"})
        wait_until(lambda: reconnected.lookup(SESSION_B).state == "done")
        assert reconnected.requests() == []
        assert (world.checkout / "executed").read_text() == "once\n"
        assert json.loads((world.checkout / "answer").read_text())["id"] == "original-request"
        conn = db.connect(world.db_path)
        try:
            assert conn.execute("SELECT reply FROM session_turns WHERE session_id = ?", (SESSION_B,)).fetchone()[0] == "Finished after restart"
        finally:
            conn.close()
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait(timeout=5)


def test_new_thread_attached_before_lost_start_response(world, worker):
    client, _ = worker
    item = put_item(world, key="note:worker-identity", title="Preserve conversation")
    conn = db.connect(world.db_path)
    try:
        conn.execute("INSERT INTO messages (text, author, state, created_at, new_cwd, new_name, item_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     ("work", "user", "sending", db.now_iso(), str(world.checkout), "test", item["id"]))
        message_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    finally:
        conn.close()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(socket_path(world.db_path)))
        connection.sendall((json.dumps({"method": "start_for_message", "args": [message_id, str(world.checkout),
            "test", "work", "gpt-6.2-sol", "high", "standard"]}) + "\n").encode())
    request = wait_until(client.requests)[0]
    conn = db.connect(world.db_path)
    try:
        assert conn.execute("SELECT session_id FROM messages WHERE id = ?", (message_id,)).fetchone()[0] == SESSION_B
        assert json.loads(conn.execute("SELECT sessions FROM items WHERE id = ?", (item["id"],)).fetchone()[0]) == [SESSION_B]
        from cockpit.delivery import mark_interrupted
        mark_interrupted(conn)
        message = conn.execute("SELECT state, detail FROM messages WHERE id = ?", (message_id,)).fetchone()
        assert message["state"] == "failed" and "Delivery uncertain" in message["detail"]
    finally:
        conn.close()
    client.answer(request["id"], {"decision": "accept"})
    wait_until(lambda: client.lookup(SESSION_B).state == "done")


def test_transport_failure_after_write_is_uncertain_and_never_replayed(tmp_path):
    path = socket_path(tmp_path / "test.db")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        client = WorkerClient(tmp_path / "test.db", "unused")
        import threading
        received = []

        def drop():
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as stream:
                received.append(json.loads(stream.readline()))

        thread = threading.Thread(target=drop)
        thread.start()
        with pytest.raises(CodexError, match="Delivery uncertain"):
            client.send(SESSION_B, "partly executed")
        thread.join(timeout=5)
        assert len(received) == 1


def test_linux_worker_uses_separate_service_and_inherits_provider_config(world, monkeypatch):
    calls = []
    monkeypatch.setattr("cockpit.codex_worker.sys.platform", "linux")
    monkeypatch.setenv("CODEX_HOME", "/private/provider-codex-home")
    monkeypatch.setattr("cockpit.codex_worker.subprocess.run", lambda args, **kwargs:
                        calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    launch(world.db_path, "codex")
    launch(world.db_path, "codex")
    args, replacement = calls
    assert args[:2] == ["systemd-run", "--user"]
    assert "--scope" not in args
    # One process killed for memory leaves the worker and its other sessions running.
    assert "--property=OOMPolicy=continue" in args
    assert "--setenv=CODEX_HOME" in args and "--setenv=PATH" in args
    assert "/private/provider-codex-home" not in args
    assert args[-3:] == [str(world.db_path), "codex", str(SRC / "cockpit")]
    assert (Path(args[-4]) / "cockpit" / "codex_worker.py").exists()
    unit, next_unit = [next(arg for arg in run if arg.startswith("--unit=")) for run in calls]
    assert unit.removesuffix(Path(args[-4]).name) == next_unit.removesuffix(Path(replacement[-4]).name)
    assert unit != next_unit



def test_failed_linux_launch_removes_its_code_copy(world, monkeypatch):
    monkeypatch.setattr("cockpit.codex_worker.sys.platform", "linux")
    monkeypatch.setattr("cockpit.codex_worker.subprocess.run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 1, "", "Unit cockpit-codex-x.service was already loaded"))
    with pytest.raises(CodexError, match="already loaded"):
        launch(world.db_path, "codex")
    assert list((world.db_path.parent / "codex-worker-code").iterdir()) == []


def test_worker_launch_waits_for_a_slow_predecessor(world, monkeypatch):
    import fcntl
    from types import SimpleNamespace

    from cockpit import codex_worker

    now = 0.0
    started = []
    client = WorkerClient(world.db_path, "codex")

    def sleep(seconds):
        nonlocal now
        now += seconds
        if now >= 65 and not owner.closed:
            owner.close()

    connection = object()

    def connect():
        if not started or now < started[0] + 2:
            raise FileNotFoundError
        return connection

    def start():
        started.append(now)

    monkeypatch.setattr(codex_worker, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(client, "_connect", connect)
    monkeypatch.setattr(client, "_launch", start)
    with (world.db_path.parent / "codex-worker.lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert client._ready() is connection
    assert len(started) == 1 and 65 <= started[0] < 66


def test_launch_refused_while_old_unit_stops_is_tried_again(world, monkeypatch):
    """systemd refuses a worker under the unit name of one still stopping; the caller starts it once that is gone."""
    command = world.checkout / "fake-codex"
    command.write_text(FAKE)
    command.chmod(0o700)
    attempts, processes = [], []

    def start_worker(db_path, command):
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise CodexError("Cannot start independent Codex worker: Unit was already loaded or has a fragment file.")
        processes.append(start_worker_process(db_path, command, SRC / "cockpit"))

    monkeypatch.setattr("cockpit.codex_worker.launch", start_worker)
    monkeypatch.setattr("cockpit.codex_worker.LAUNCH_RETRY", 0.1)
    try:
        assert WorkerClient(world.db_path, str(command)).sessions() == []
        assert len(attempts) == 2
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=5)

def test_macos_worker_is_a_separate_launchd_job(world, monkeypatch):
    import plistlib

    calls = []
    monkeypatch.setattr("cockpit.codex_worker.sys.platform", "darwin")
    monkeypatch.setattr("cockpit.codex_worker.subprocess.run", lambda args, **kwargs:
                        calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    launch(world.db_path, "codex")
    [args] = calls
    assert args[:2] == ["launchctl", "bootstrap"]
    path = Path(args[-1])
    assert path.stat().st_mode & 0o777 == 0o600
    job = plistlib.loads(path.read_bytes())
    assert job["Label"].startswith("cockpit.codex.")
    assert job["EnvironmentVariables"]["PATH"] == os.environ["PATH"]
    assert job["ProgramArguments"][-3:] == [str(world.db_path), "codex", str(SRC / "cockpit")]


def test_worker_loss_fails_active_turn_without_replaying_it(world, worker):
    client, processes = worker
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(socket_path(world.db_path)))
        connection.sendall((json.dumps({"method": "start", "args": [str(world.checkout),
            "test", "work", "gpt-6.2-sol", "high", "standard"]}) + "\n").encode())
    wait_until(client.requests)
    processes[0].terminate()
    processes[0].wait(timeout=5)
    reconnected = WorkerClient(world.db_path, client.command)
    assert reconnected.lookup(SESSION_B).state == "failed"
    assert "worker stopped" in reconnected.lookup(SESSION_B).detail
    assert reconnected.requests() == []
    assert (world.checkout / "executed").read_text() == "once\n"


def fill_listen_queue(path: Path) -> list[socket.socket]:
    """Connections that wait unaccepted until the listener's queue is full, as when the worker is slow to accept."""
    waiting = []
    while True:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(1)
        try:
            connection.connect(str(path))
        except BlockingIOError:
            connection.close()
            return waiting
        waiting.append(connection)
        assert len(waiting) < 1000, "the listen queue never filled"


def test_worker_queues_many_callers_while_slow_to_accept(world):
    from cockpit.codex_worker import WorkerServer
    path = socket_path(world.db_path)
    # The server is made but never accepts, as when a busy host starves its accept loop.
    with WorkerServer(path, agent=None, installed=SRC / "cockpit") as _server:
        waiting = fill_listen_queue(path)
        try:
            # socketserver's default queue held 5, and the 7th caller failed with EAGAIN.
            assert len(waiting) > 100
        finally:
            for connection in waiting:
                connection.close()


def test_full_listen_queue_waits_for_room(tmp_path, monkeypatch):
    import threading
    import types

    from cockpit import codex_worker
    refused = threading.Event()

    def sleep(seconds):
        refused.set()
        time.sleep(seconds)

    # The listener makes room only once the client has been refused, so the call passes only by waiting for room.
    monkeypatch.setattr(codex_worker, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep))
    path = socket_path(tmp_path / "test.db")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(10)
        waiting = fill_listen_queue(path)

        def accept_after_refusal():
            if not refused.wait(timeout=10):
                return
            for _ in waiting:
                listener.accept()[0].close()
            connection, _ = listener.accept()
            with connection, connection.makefile("rwb") as stream:
                stream.readline()
                stream.write(b'{"result": []}\n')

        thread = threading.Thread(target=accept_after_refusal, daemon=True)
        thread.start()
        try:
            assert WorkerClient(tmp_path / "test.db", "unused").sessions() == []
            assert refused.is_set()
        finally:
            thread.join(timeout=10)
            for connection in waiting:
                connection.close()
        assert not thread.is_alive()


def test_a_call_that_gives_codex_work_waits_out_a_slow_resume(tmp_path, monkeypatch):
    # SPEC SESSION-35: a send may wait for its thread's resume, and behind another thread's resume, so it outlasts
    # one; a call that only reads keeps the short wait.
    import threading

    from cockpit import codex_agent
    assert codex_worker.NEW_WORK_WAIT > codex_agent.RESUME_SECONDS
    monkeypatch.setattr(codex_worker, "CALL_WAIT", 0.3)
    monkeypatch.setattr(codex_worker, "NEW_WORK_WAIT", 10)
    path = socket_path(tmp_path / "test.db")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(2)
        listener.settimeout(10)

        def answer_slowly():
            for _ in range(2):
                connection, _ = listener.accept()
                with connection, connection.makefile("rb") as request:
                    request.readline()
                    time.sleep(1)
                    try:
                        connection.sendall(b'{"result": null}\n')
                    except OSError:
                        # The caller with the short wait has gone.
                        pass

        thread = threading.Thread(target=answer_slowly, daemon=True)
        thread.start()
        try:
            client = WorkerClient(tmp_path / "test.db", "unused")
            client.send(SESSION_B, "hi", False)
            with pytest.raises(CodexError, match="connection to Codex worker broke"):
                client.sessions()
        finally:
            thread.join(timeout=10)
        assert not thread.is_alive()


class FlakyCodex:
    """A Codex worker that lists once, then cannot be reached."""

    def __init__(self, session) -> None:
        self.listed, self.session = [session], session

    def sessions(self):
        if not self.listed:
            raise CodexError("Codex worker unavailable; no request was sent: [Errno 11] Resource temporarily unavailable")
        return [self.listed.pop()]


def test_pages_keep_last_codex_sessions_when_worker_is_busy(world, caplog):
    from fastapi.testclient import TestClient

    from tests.conftest import ORIGIN, make_session
    item = put_item(world, key="note:busy-worker", title="Busy worker")
    codex = FlakyCodex(make_session(SESSION_B, pid=None, cwd=str(world.checkout)))
    cache = ProviderSessions(None, codex)
    client = TestClient(create_app(world.settings, world.deliverer, cache, world.spend_index, world.codex_index, [], read_view),
                        base_url=ORIGIN)
    assert [s.session_id for s in cache.get()] == [SESSION_B]
    response = client.get(f"/api/items/{item['id']}/history", headers=world.agent())
    assert response.status_code == 200
    assert [s.session_id for s in cache.last()] == [SESSION_B]
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "last Codex sessions" in r.getMessage()]
    assert len(errors) == 2
    # Deciding whether a session exists, or how many work for delivery's limit, still needs the worker's answer.
    with pytest.raises(CodexError):
        cache.snapshot(wait=True)
    with pytest.raises(CodexError):
        cache.current()


def test_no_codex_sessions_listed_yet_is_an_error(world):
    codex = FlakyCodex(None)
    codex.listed = []
    with pytest.raises(CodexError):
        ProviderSessions(None, codex).get()


def test_an_agent_s_message_to_a_listed_claude_session_waits_for_no_codex_worker(world):
    from fastapi.testclient import TestClient

    from tests.conftest import ORIGIN, SESSION_A, FakeCache, make_session
    codex = FlakyCodex(None)
    codex.listed = []
    cache = ProviderSessions(FakeCache([make_session(SESSION_A, pid=None)]), codex)
    client = TestClient(create_app(world.settings, world.deliverer, cache, world.spend_index, world.codex_index, [], read_view),
                        base_url=ORIGIN)
    sent = client.post("/api/messages", json={"text": "CI is green", "target": {"session_id": SESSION_A}},
                       headers=world.agent("app-pr"))
    assert sent.status_code == 200, sent.text


def test_idle_worker_on_older_code_hands_new_work_to_a_worker_on_installed_code(world, tmp_path, monkeypatch):
    """A deploy leaves the worker running; its next new work starts a worker on the deployed code instead."""
    import shutil
    import threading
    command = world.checkout / "fake-codex"
    command.write_text(FAKE)
    command.chmod(0o700)
    deployed = tmp_path / "deployed" / "cockpit"
    shutil.copytree(SRC / "cockpit", deployed, ignore=shutil.ignore_patterns("__pycache__"))
    (deployed / "codex_worker.py").write_text((deployed / "codex_worker.py").read_text() + "\n# deployed later\n")
    # The first worker runs code older than `deployed`; the one after it runs that code.
    installed, processes = [deployed, SRC / "cockpit"], []
    monkeypatch.setattr("cockpit.codex_worker.launch", lambda db_path, command:
                        processes.append(start_worker_process(db_path, command, installed.pop(0))))
    client = WorkerClient(world.db_path, str(command))
    try:
        assert client.sessions() == []
        started = threading.Thread(target=client.start, args=(world.checkout, "test", "work", "gpt-6.2-sol", "high", "standard"))
        started.start()
        request = wait_until(client.requests)[0]
        assert len(processes) == 2
        assert processes[0].wait(timeout=10) == 0
        client.answer(request["id"], {"decision": "accept"})
        started.join(timeout=10)
        wait_until(lambda: client.lookup(SESSION_B).state == "done")
        assert (world.checkout / "executed").read_text() == "once\n"
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=5)


def test_worker_with_open_codex_work_keeps_taking_new_work(world):
    agent = CodexAgent(world.db_path, "unused")
    agent._active["thread"] = ("turn", "item")
    assert not agent.retire_if_idle(lambda: True)
    agent._active.clear()
    agent._pending["request"] = {}
    assert not agent.retire_if_idle(lambda: True)
    agent._pending.clear()
    assert not agent.retire_if_idle(lambda: False)
    assert agent.retire_if_idle(lambda: True)
    with pytest.raises(WorkerRetired):
        agent.start(world.checkout, "test", "work", "gpt-6.2-sol", "high", "standard")


def test_worker_removes_the_code_copies_of_earlier_workers(world, monkeypatch):
    from cockpit import codex_worker
    releases = world.db_path.parent / "codex-worker-code"
    for name in ("old", "own", "starting"):
        (releases / name / "cockpit").mkdir(parents=True)
    two_hours_ago = time.time() - 7200
    os.utime(releases / "old", (two_hours_ago, two_hours_ago))
    monkeypatch.setattr(codex_worker, "__file__", str(releases / "own" / "cockpit" / "codex_worker.py"))
    codex_worker._remove_other_copies(world.db_path)
    assert sorted(path.name for path in releases.iterdir()) == ["own", "starting"]


def test_retiring_worker_answers_calls_already_connected(world):
    """Calls that reached the old worker before it removed its socket get answers; none breaks off unanswered."""
    import threading
    import types

    from cockpit.codex_worker import WorkerServer

    def start(*args):
        raise WorkerRetired("retired")
    agent = types.SimpleNamespace(retire_if_idle=lambda outdated: True, start=start, sessions=lambda: [])
    path = socket_path(world.db_path)

    def call(connection, method, args):
        connection.sendall((json.dumps({"method": method, "args": args}) + "\n").encode())
        return json.loads(connection.makefile().readline())

    with WorkerServer(path, agent=agent, installed=SRC / "cockpit") as server:
        serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        serving.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as first, \
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as second:
            first.connect(str(path))
            second.connect(str(path))
            assert call(first, "start", [str(world.checkout), "test", "work", "gpt-6.2-sol", "high", "standard"])["retired"]
            assert not path.exists()
            time.sleep(0.2)
            assert call(second, "sessions", []) == {"result": []}
        serving.join(timeout=5)
        assert not serving.is_alive()


def test_worker_session_rows_read_across_the_release_that_dropped_intent(world):
    """A worker outlives a deploy or rollback, so its rows keep the `intent` an older client requires."""
    import dataclasses
    import threading
    import types

    from cockpit.codex_worker import WorkerServer
    from cockpit.sessions import Session, from_fields
    from tests.conftest import make_session

    listed = make_session(SESSION_B, None)
    agent = types.SimpleNamespace(retire_if_idle=lambda outdated: False, sessions=lambda: [listed],
                                  lookup=lambda session_id: listed)
    old_names = {field.name for field in dataclasses.fields(Session)} | {"intent"}
    path = socket_path(world.db_path)

    def call(method, args):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(str(path))
            connection.sendall((json.dumps({"method": method, "args": args}) + "\n").encode())
            return json.loads(connection.makefile().readline())["result"]

    with WorkerServer(path, agent=agent, installed=SRC / "cockpit") as server:
        serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        serving.start()
        try:
            rows = call("sessions", []) + [call("lookup", [SESSION_B])]
        finally:
            server.shutdown()
            serving.join(timeout=5)
    for row in rows:
        assert set(row) == old_names
        assert from_fields(row) == listed
    assert from_fields(dataclasses.asdict(listed)) == listed


def test_worker_raises_the_open_file_limit_its_app_server_inherits(tmp_path):
    """launchd starts the worker with room for 256 open files, which app-server ran out of after a few days."""
    import resource

    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 1024:
        pytest.skip("this host's hard limit leaves nothing to raise")
    script = ("import resource, subprocess, sys; from cockpit import codex_worker; codex_worker.raise_open_files(); "
              "print(subprocess.run([sys.executable, '-c', 'import resource; "
              "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])'], capture_output=True, text=True).stdout)")
    child = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                           env={**os.environ, "PYTHONPATH": str(SRC)},
                           preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard)))
    expected = codex_worker.OPEN_FILES if hard == resource.RLIM_INFINITY else min(codex_worker.OPEN_FILES, hard)
    assert int(child.stdout) == expected


@pytest.mark.parametrize(
    ("soft", "hard", "raised"),
    [(256, "infinity", 10240), (256, 4096, 4096), (20000, "infinity", None), ("infinity", "infinity", None)],
)
def test_the_open_file_limit_rises_within_the_hard_limit_and_never_falls(monkeypatch, soft, hard, raised):
    import resource

    limits = {"infinity": resource.RLIM_INFINITY}
    current = (limits.get(soft, soft), limits.get(hard, hard))
    calls = []
    monkeypatch.setattr(resource, "getrlimit", lambda kind: current)
    monkeypatch.setattr(resource, "setrlimit", lambda kind, value: calls.append(value))
    codex_worker.raise_open_files()
    assert calls == ([] if raised is None else [(raised, current[1])])


def test_a_refused_open_file_limit_is_logged_and_the_worker_still_starts(monkeypatch, caplog):
    import resource

    def refuse(kind, value):
        raise ValueError("current limit exceeds maximum limit")

    monkeypatch.setattr(resource, "getrlimit", lambda kind: (256, resource.RLIM_INFINITY))
    monkeypatch.setattr(resource, "setrlimit", refuse)
    codex_worker.raise_open_files()
    assert "Could not raise the open-file limit from 256 to 10240" in caplog.text
