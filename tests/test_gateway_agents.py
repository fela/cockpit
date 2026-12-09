"""The connector gateway for Cockpit's Gemini sessions (gateway_agents.py, SPEC SESSION-39)."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from cockpit import config, connector_gateway, gateway_agents, gateway_cli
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


def test_the_gateway_answers_the_agents_token_and_its_own_servers_port(gateway) -> None:  # noqa: F811
    client, server, _, _, _ = gateway
    gateway_agents.enable(server.store, "read")
    [entry] = gateway_agents.mcp_servers(server.store.folder, 8790)
    headers = {each["name"]: each["value"] for each in entry["headers"]}
    listed = rpc(client, headers["Authorization"].removeprefix("Bearer "), "tools/list",
                 headers={"host": "127.0.0.1:8790"})
    assert listed.status_code == 200
    assert "linear__get_issue" in [tool["name"] for tool in listed.json()["result"]["tools"]]
    assert connector_gateway.hosts(PORT) == {"127.0.0.1:8790", "127.0.0.1:18790", f"127.0.0.1:{PORT}"}
