"""The connector gateway for Cockpit's Gemini sessions, which it runs over ACP (SPEC SESSION-39).

An administrator turns it on with `cockpit connectors agents enable --access read|read_write`. That makes one
gateway client, "Cockpit agents", a name `client create` refuses, and keeps its token in a private file beside the gateway's store, since the store
keeps only a token's hash. From then on, each session Cockpit starts or loads on an agent in AGENTS that can reach an
MCP server over HTTP gets the gateway as one, with that token. `disable` revokes every client of that name and removes the file. The gateway
checks the token on every request, so revoking also cuts off sessions already running.

The agent process holds the token while it runs, and its CLI may keep it in its own session files. That stays within
the boundary docs/CONNECTOR-GATEWAY.md describes: the OS account that runs Cockpit is trusted.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

from cockpit import config
from cockpit.connector_gateway import MCP_PATH
from cockpit.gateway_store import GatewayError, Store, _private

log = logging.getLogger(__name__)

# The agents' client in `cockpit connectors client list`, and the file beside the store that keeps its token.
CLIENT_NAME = "Cockpit agents"
FILE = "agents-client.json"
# What an agent calls the gateway among its MCP servers.
SERVER_NAME = "connectors"
# The ACP providers whose sessions get the gateway. Grok Build (1.0.106) drops every MCP tool whose name holds "__", and
# every gateway tool's does (linear__get_issue), so a Grok session would see none of them.
AGENTS = frozenset({"gemini"})


def _read(folder: Path) -> dict[str, str] | None:
    """The saved client, or None when agents have none. A file that is not private, or not one Cockpit wrote, raises."""
    path = folder / FILE
    try:
        _private(path, False)
    except FileNotFoundError:
        return None
    saved = json.loads(path.read_text())
    if (not isinstance(saved, dict) or not isinstance(saved.get("id"), str)
            or not isinstance(saved.get("token"), str) or not saved["token"].startswith("cgw_")):
        raise GatewayError(f"{path}: not a Cockpit agents client")
    return {"id": saved["id"], "token": saved["token"]}


def _write(folder: Path, saved: dict[str, str]) -> None:
    """Save the client private from the start, replacing any before it in one step."""
    new = folder / (FILE + ".new")
    new.unlink(missing_ok=True)
    descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(saved, handle)
    os.replace(new, folder / FILE)


def enable(store: Store, access: str) -> str:
    """Give agents a new client with `access`, revoking every one before. Returns the new client's id."""
    return store.replace_client(CLIENT_NAME, access,
                                lambda identity, token: _write(store.folder, {"id": identity, "token": token}))


def disable(store: Store) -> bool:
    """Revoke every client agents were given and remove the saved token, readable or not. False when there was
    neither."""
    path = store.folder / FILE
    saved = os.path.lexists(path)
    return bool(store.revoke_named(CLIENT_NAME, lambda: path.unlink(missing_ok=True))) or saved


def mcp_servers(folder: Path, port: int) -> list[dict[str, Any]]:
    """What a session's `mcpServers` holds: the gateway on this server's own loopback `port`, with the agents' token,
    or nothing when agents have no client. A client that cannot be read or checked, was revoked, or whose saved token
    the store does not know is logged, and the session starts without the gateway rather than not at all."""
    if not (folder / FILE).exists():  # checked first, so a setup without the gateway never makes its folder
        return []
    try:
        saved = _read(folder)
        if saved is None:
            return []
        if Store(folder).authenticate("Bearer " + saved["token"]) != saved["id"]:  # as the gateway will check it
            raise GatewayError("it was revoked, or the store does not know its saved token")
    except (GatewayError, OSError, ValueError, sqlite3.Error) as exc:
        log.error("Sessions start without the connector gateway: its agents client is unusable: %s", exc)
        return []
    return [{"type": "http", "name": SERVER_NAME, "url": config.loopback_base(port) + MCP_PATH,
             "headers": [{"name": "Authorization", "value": "Bearer " + saved["token"]}]}]
