"""The connector gateway for Cockpit's Gemini sessions (gateway_agents.py, SPEC SESSION-40)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from cockpit import config, gateway_agents, gateway_cli
from cockpit.acp_agent import AcpAgent
from cockpit.gateway_store import Store
from tests.test_acp_agent import idle, put_agents_on_path, received, start, wait_until
from tests.test_connector_gateway import gateway, rpc  # noqa: F401 (gateway is a fixture)

PORT = 8791


@pytest.fixture
def agent(db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A Gemini agent that says it reaches MCP servers over HTTP, as the real ones do, on a server listening on PORT."""
    monkeypatch.setenv("FAKE_ACP_ARGS", str(tmp_path / "args.jsonl"))
    monkeypatch.setenv("FAKE_ACP_HTTP_MCP", "1")
    put_agents_on_path(tmp_path / "bin", monkeypatch)
    agent = AcpAgent(db_path, "gemini", gateway_port=PORT)
    yield agent
    for connection in agent._connections.values():
        connection.close()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    from cockpit import db

    path = tmp_path / "cockpit.db"
    conn = db.connect(path)
    db.migrate(conn)
    conn.close()
    return path


def sessions_sent(tmp_path: Path) -> list[dict]:
    return [each["params"] for each in received(tmp_path) if each.get("method") in ("session/new", "session/load")]


def load_again(agent: AcpAgent, tmp_path: Path, sid: str) -> None:
    """End the agent's process, so the session's next message loads it again."""
    agent._connections[("agy acp", str(tmp_path))].close()
    wait_until(lambda: sid not in agent._loaded)
    agent.send(sid, "Say hello again", restart=False)
    wait_until(lambda: idle(agent, sid))


def test_new_and_loaded_sessions_get_the_gateway_with_the_agents_token(agent: AcpAgent, db_path: Path,
                                                                       tmp_path: Path) -> None:
    store = Store(db_path.parent / "connectors")
    identity = gateway_agents.enable(store, "read_write")
    token = json.loads((store.folder / gateway_agents.FILE).read_text())["token"]
    sid = start(agent, tmp_path, "Say hello", "default")
    wait_until(lambda: idle(agent, sid))
    load_again(agent, tmp_path, sid)
    server = {"type": "http", "name": "connectors", "url": f"http://127.0.0.1:{PORT}/api/connectors/mcp",
              "headers": [{"name": "Authorization", "value": f"Bearer {token}"}]}
    assert [each["mcpServers"] for each in sessions_sent(tmp_path)] == [[server], [server]]
    assert store.authenticate(f"Bearer {token}") == identity
    assert [(each["name"], each["access"]) for each in store.clients()] == [("Cockpit agents", "read_write")]


def test_sessions_get_no_servers_until_the_gateway_is_on_for_agents(agent: AcpAgent, db_path: Path,
                                                                     tmp_path: Path) -> None:
    sid = start(agent, tmp_path, "Say hello", "default")
    wait_until(lambda: idle(agent, sid))
    assert sessions_sent(tmp_path)[0]["mcpServers"] == []
    assert not (db_path.parent / "connectors").exists()  # a setup without the gateway never makes its folder


def test_an_agent_without_http_mcp_gets_no_servers(agent: AcpAgent, db_path: Path, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    gateway_agents.enable(Store(db_path.parent / "connectors"), "read")
    monkeypatch.delenv("FAKE_ACP_HTTP_MCP")
    sid = start(agent, tmp_path, "Say hello", "default")
    wait_until(lambda: idle(agent, sid))
    assert sessions_sent(tmp_path)[0]["mcpServers"] == []


@pytest.mark.parametrize(("provider", "port"), [("grok", PORT), ("gemini", None)])
def test_grok_and_a_server_without_a_port_give_sessions_no_servers(provider: str, port: int | None, db_path: Path,
                                                                   tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Grok Build drops every gateway tool (gateway_agents.AGENTS), so its sessions get none even when it reaches HTTP."""
    gateway_agents.enable(Store(db_path.parent / "connectors"), "read")
    monkeypatch.setenv("FAKE_ACP_ARGS", str(tmp_path / "args.jsonl"))
    monkeypatch.setenv("FAKE_ACP_HTTP_MCP", "1")
    put_agents_on_path(tmp_path / "bin", monkeypatch)
    agent = AcpAgent(db_path, provider, gateway_port=port)
    try:
        sid = start(agent, tmp_path, "Say hello", "default")
        wait_until(lambda: idle(agent, sid))
    finally:
        for connection in agent._connections.values():
            connection.close()
    assert sessions_sent(tmp_path)[0]["mcpServers"] == []


def test_a_client_revoked_from_the_list_or_a_file_left_open_starts_sessions_without_the_gateway(
        db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = db_path.parent / "connectors"
    store = Store(folder)
    identity = gateway_agents.enable(store, "read")
    store.revoke(identity)
    with caplog.at_level(logging.ERROR, logger="cockpit.gateway_agents"):
        assert gateway_agents.mcp_servers(folder, PORT) == []
        gateway_agents.enable(store, "read")
        (folder / gateway_agents.FILE).chmod(0o644)
        assert gateway_agents.mcp_servers(folder, PORT) == []
    assert len(caplog.records) == 2
    assert all("cgw_" not in each.getMessage() for each in caplog.records)


def test_enabling_again_replaces_the_client_and_disabling_revokes_it(db_path: Path) -> None:
    store = Store(db_path.parent / "connectors")
    first = gateway_agents.enable(store, "read")
    first_token = json.loads((store.folder / gateway_agents.FILE).read_text())["token"]
    second = gateway_agents.enable(store, "read_write")
    path = store.folder / gateway_agents.FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert store.authenticate(f"Bearer {first_token}") is None
    assert [(each["id"], each["revoked"] is None) for each in store.clients()] == [(first, False), (second, True)]
    assert gateway_agents.disable(store)
    assert not path.exists() and all(each["revoked"] for each in store.clients())
    assert not gateway_agents.disable(store)


def test_cli_turns_the_gateway_on_and_off_for_agents_without_printing_the_token(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "cockpit.db")
    assert gateway_cli.main(["agents", "enable", "--access", "read"]) == 0
    said = capsys.readouterr().out
    token = json.loads((tmp_path / "connectors" / gateway_agents.FILE).read_text())["token"]
    assert "read access" in said and token not in said
    assert gateway_cli.main(["agents", "disable"]) == 0
    assert "revoked" in capsys.readouterr().out
    assert gateway_cli.main(["agents", "disable"]) == 0
    assert "no gateway client" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        gateway_cli.main(["agents", "enable"])


def active(store: Store) -> list[str]:
    return [each["id"] for each in store.clients() if each["revoked"] is None]


def saved(store: Store) -> dict[str, str]:
    return json.loads((store.folder / gateway_agents.FILE).read_text())


@pytest.mark.parametrize("command", ["enable", "disable"])
def test_enable_and_disable_revoke_the_clients_an_interrupted_enable_left(command: str, db_path: Path) -> None:
    """A process killed between saving a new client and revoking the old one leaves both active, one of them unsaved."""
    store = Store(db_path.parent / "connectors")
    gateway_agents.enable(store, "read")
    _, unsaved_token = store.create_client(gateway_agents.CLIENT_NAME, "read_write")
    other, other_token = store.create_client("Laptop Codex", "read")
    if command == "enable":
        identity = gateway_agents.enable(store, "read")
        assert active(store) == [other, identity] and saved(store)["id"] == identity
    else:
        assert gateway_agents.disable(store)
        assert active(store) == [other]
    assert store.authenticate(f"Bearer {unsaved_token}") is None
    assert store.authenticate(f"Bearer {other_token}") == other


def test_enables_run_at_the_same_time_leave_one_client_the_saved_one(db_path: Path) -> None:
    store = Store(db_path.parent / "connectors")
    gate = threading.Barrier(8, timeout=60)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            gate.wait()
            gateway_agents.enable(store, "read")
        except BaseException as exc:
            errors.append(exc)

    # Daemon threads with a time limit, so a deadlock fails the test instead of hanging the run.
    threads = [threading.Thread(target=run, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 60
    for thread in threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert active(store) == [saved(store)["id"]]
    assert store.authenticate(f"Bearer {saved(store)['token']}") == saved(store)["id"]
    assert gateway_agents.disable(store) and active(store) == []


def test_a_failed_save_keeps_the_client_before(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(db_path.parent / "connectors")
    identity = gateway_agents.enable(store, "read")
    before = saved(store)

    def fail(folder: Path, client: dict[str, str]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(gateway_agents, "_write", fail)
    with pytest.raises(OSError):
        gateway_agents.enable(store, "read_write")
    assert active(store) == [identity] and saved(store) == before


def test_disable_removes_a_saved_client_it_cannot_read(db_path: Path) -> None:
    store = Store(db_path.parent / "connectors")
    gateway_agents.enable(store, "read")
    (store.folder / gateway_agents.FILE).write_text("not json")
    assert gateway_agents.disable(store)
    assert active(store) == [] and not (store.folder / gateway_agents.FILE).exists()


def test_a_token_the_store_does_not_know_starts_sessions_without_the_gateway(
        db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = Store(db_path.parent / "connectors")
    gateway_agents.enable(store, "read")
    path = store.folder / gateway_agents.FILE
    path.write_text(json.dumps(saved(store) | {"token": "cgw_stale"}))
    with caplog.at_level(logging.ERROR, logger="cockpit.gateway_agents"):
        assert gateway_agents.mcp_servers(store.folder, PORT) == []
    assert "does not know its saved token" in caplog.text and "cgw_" not in caplog.text


def test_a_locked_store_starts_sessions_without_the_gateway(
        db_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    store = Store(db_path.parent / "connectors")
    gateway_agents.enable(store, "read")
    connect = sqlite3.connect
    holder = connect(store.path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **kwargs | {"timeout": 0}))
    try:
        with caplog.at_level(logging.ERROR, logger="cockpit.gateway_agents"):
            assert gateway_agents.mcp_servers(store.folder, PORT) == []
    finally:
        holder.close()
    assert "database is locked" in caplog.text and "cgw_" not in caplog.text


def test_client_create_refuses_the_agents_client_name(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "cockpit.db")
    command = ["client", "create", gateway_agents.CLIENT_NAME, "--access", "read", "--show-token"]
    assert gateway_cli.main(command) != 0
    assert "agents enable" in capsys.readouterr().err
    assert Store(tmp_path / "connectors").clients() == []


@pytest.fixture
def named_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server is configured to listen on PORT. Request it before `gateway`, which builds the app."""
    setup = replace(config.setup(), port=PORT)
    monkeypatch.setattr(config, "setup", lambda: setup)


def test_a_server_on_a_named_port_answers_the_agents_token_there(named_port, gateway) -> None:  # noqa: F811
    client, server, _, _, _ = gateway
    gateway_agents.enable(server.store, "read")
    [entry] = gateway_agents.mcp_servers(server.store.folder, PORT)
    assert entry["url"] == f"http://127.0.0.1:{PORT}/api/connectors/mcp"
    token = {each["name"]: each["value"] for each in entry["headers"]}["Authorization"].removeprefix("Bearer ")
    listed = rpc(client, token, "tools/list", headers={"host": f"127.0.0.1:{PORT}"})
    assert listed.status_code == 200, listed.text
    assert "linear__get_issue" in [tool["name"] for tool in listed.json()["result"]["tools"]]
    other = rpc(client, token, "tools/list", headers={"host": f"127.0.0.1:{PORT + 1}"})
    assert other.status_code != 200
