"""Private connector identities, hashed client credentials, and metadata-only audits.

The OS account that runs Cockpit is trusted. The ordinary Cockpit bearer token cannot read this store through HTTP.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

PROVIDERS = {
    "linear": "https://mcp.linear.app/mcp",
    "slack": "https://mcp.slack.com/mcp",
    "notion": "https://mcp.notion.com/mcp",
}
CLIENT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,79}")
ACCESS = frozenset({"read", "read_write"})


class GatewayError(Exception):
    """A safe error message. Upstream bodies and exceptions may contain credentials and stay out of it."""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _private(path: Path, directory: bool) -> None:
    found = path.lstat()
    expected = stat.S_ISDIR(found.st_mode) if directory else stat.S_ISREG(found.st_mode)
    if not expected or found.st_uid != os.getuid() or stat.S_IMODE(found.st_mode) & 0o077:
        raise GatewayError(f"{path}: requires an owned {'0700 directory' if directory else '0600 file'}")


def _private_database(path: Path) -> None:
    _private(path, False)
    for side in ("-wal", "-shm"):
        try:
            _private(path.with_name(path.name + side), False)
        except FileNotFoundError:
            pass


class Store:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        _private(folder, True)
        self.path = folder / "gateway.sqlite3"
        # Only a new file is opened here: closing any descriptor on an open database drops the locks of every
        # connection this process holds on it, and another process can then delete the write-ahead log under them.
        try:
            descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        _private_database(self.path)
        # Held open for the store's life: when the last open connection closes, SQLite moves the log back into the
        # database and waits for the disk, which would make every transaction wait. It counts as open once it has read.
        self.held_open = sqlite3.connect(self.path, timeout=20, isolation_level=None, check_same_thread=False)
        # Switching a database to write-ahead logging turns a read lock into a write lock, and SQLite fails that at
        # once, without waiting out the timeout, while another store is partway through its own switch. Stores that
        # start together retry; once one has switched it, the others' switch has nothing to write.
        deadline = time.monotonic() + 20
        while True:
            try:
                self.held_open.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as error:
                if error.sqlite_errorname != "SQLITE_BUSY" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        self.held_open.execute("SELECT 1 FROM sqlite_schema").fetchall()
        with self.connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS clients (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                    created REAL NOT NULL, revoked REAL,
                    access TEXT NOT NULL CHECK (access IN ('read', 'read_write'))
                )
            """)
            # Existing credentials retain read access. Run the migration under the same immediate transaction
            # as the schema check, so concurrent server/administrator startup cannot add the column twice.
            if "access" not in {row["name"] for row in conn.execute("PRAGMA table_info(clients)")}:
                conn.execute("ALTER TABLE clients ADD COLUMN access TEXT NOT NULL DEFAULT 'read' "
                             "CHECK (access IN ('read', 'read_write'))")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS providers (
                    name TEXT PRIMARY KEY, config TEXT NOT NULL, grant TEXT, pending TEXT,
                    generation TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, client TEXT, provider TEXT,
                    tool TEXT, status TEXT NOT NULL
                )
            """)

    def connection(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """A transaction whose commit waits for the disk, so a power cut cannot undo a credential or access change."""
        return self.transaction("FULL")

    def call_log(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """A transaction for a tool call's audit records. Its commit returns before the disk flush: a power cut can
        lose the latest call records, while a crash of Cockpit loses none, and neither corrupts the database."""
        return self.transaction("NORMAL")

    @contextlib.contextmanager
    def transaction(self, synchronous: str) -> Generator[sqlite3.Connection]:
        _private_database(self.path)
        conn = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA synchronous = {synchronous}")
        try:
            # An immediate transaction serializes credential changes across server workers and CLI processes.
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def provider_lock(self, name: str) -> Generator[None]:
        if name not in PROVIDERS:
            raise GatewayError("Unknown connector")
        path = self.folder / f"{name}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            _private(path, False)
            deadline = time.monotonic() + 20
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise GatewayError(f"{name} credential operation is busy; try again") from None
                    time.sleep(0.025)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def audit(conn: sqlite3.Connection, status: str, client: str | None, provider: str | None,
              tool: str | None) -> None:
        conn.execute("INSERT INTO audit (at, client, provider, tool, status) VALUES (?, ?, ?, ?, ?)",
                     (time.time(), client, provider, tool, status))

    def create_client(self, name: str, access: str) -> tuple[str, str]:
        with self.connection() as conn:
            return self._create_client(conn, name, access)

    def replace_client(self, name: str, access: str, save: Callable[[str, str], None]) -> str:
        """Make a client the only active one named `name`, and return its id. `save` gets its id and token before the
        change commits, so a failed save leaves the clients as they were, and concurrent calls save in commit order."""
        with self.connection() as conn:
            self._revoke_named(conn, name)
            identity, token = self._create_client(conn, name, access)
            save(identity, token)
        return identity

    def revoke_named(self, name: str, forget: Callable[[], None]) -> int:
        """Revoke every active client named `name`, and return how many. `forget` runs before the change commits,
        so no concurrent `replace_client` saves between the two."""
        with self.connection() as conn:
            revoked = self._revoke_named(conn, name)
            forget()
        return revoked

    def _revoke_named(self, conn: sqlite3.Connection, name: str) -> int:
        active = conn.execute("SELECT id FROM clients WHERE name = ? AND revoked IS NULL", (name,)).fetchall()
        for row in active:
            conn.execute("UPDATE clients SET revoked = ? WHERE id = ?", (time.time(), row["id"]))
            self.audit(conn, "client.revoked", row["id"], None, None)
        return len(active)

    def _create_client(self, conn: sqlite3.Connection, name: str, access: str) -> tuple[str, str]:
        if CLIENT_NAME.fullmatch(name) is None:
            raise GatewayError("Client name must use 1–80 letters, numbers, spaces, dots, underscores or hyphens")
        if access not in ACCESS:
            raise GatewayError("Client access must be read or read_write")
        identity, token = secrets.token_hex(12), "cgw_" + secrets.token_urlsafe(40)
        conn.execute("INSERT INTO clients (id, name, token_hash, created, revoked, access) VALUES (?, ?, ?, ?, NULL, ?)",
                     (identity, name, hashlib.sha256(token.encode()).hexdigest(), time.time(), access))
        self.audit(conn, "client.created", identity, None, None)
        return identity, token

    def clients(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            return [dict(row) for row in conn.execute("SELECT id, name, created, revoked, access FROM clients ORDER BY created")]

    def access(self, client: str) -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT access FROM clients WHERE id=? AND revoked IS NULL", (client,)).fetchone()
        if row is None:
            raise GatewayError("Gateway client was revoked or does not exist")
        if row["access"] not in ACCESS:
            raise GatewayError("Gateway client has invalid access")
        return row["access"]

    def update_access(self, client: str, access: str) -> None:
        if access not in ACCESS:
            raise GatewayError("Client access must be read or read_write")
        with self.connection() as conn:
            if conn.execute("UPDATE clients SET access=? WHERE id=? AND revoked IS NULL", (access, client)).rowcount != 1:
                raise GatewayError("Active client not found")
            self.audit(conn, "client.access." + access, client, None, None)

    def authenticate(self, header: str | None) -> str | None:
        if not header or not header.startswith("Bearer cgw_") or len(header) > 200:
            return None
        hashed = hashlib.sha256(header.removeprefix("Bearer ").encode()).hexdigest()
        with self.connection() as conn:
            row = conn.execute("SELECT id, token_hash FROM clients WHERE token_hash = ? AND revoked IS NULL",
                               (hashed,)).fetchone()
        return row["id"] if row and hmac.compare_digest(row["token_hash"], hashed) else None

    def revoke(self, client: str) -> None:
        with self.connection() as conn:
            if conn.execute("UPDATE clients SET revoked = ? WHERE id = ? AND revoked IS NULL",
                            (time.time(), client)).rowcount != 1:
                raise GatewayError("Active client not found")
            self.audit(conn, "client.revoked", client, None, None)

    @staticmethod
    def active(conn: sqlite3.Connection, client: str, provider: str, generation: str, required_access: str) -> bool:
        if required_access not in ACCESS:
            raise ValueError("Invalid required access")
        return bool(
            conn.execute("SELECT 1 FROM clients WHERE id = ? AND revoked IS NULL AND (? = 'read' OR access = ?)",
                         (client, required_access, required_access)).fetchone()
            and conn.execute("SELECT 1 FROM providers WHERE name = ? AND generation = ? AND grant IS NOT NULL",
                             (provider, generation)).fetchone()
        )

    def provider(self, name: str) -> dict[str, Any]:
        if name not in PROVIDERS:
            raise GatewayError("Unknown connector")
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM providers WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise GatewayError(f"Configure {name} with cockpit connectors configure first")
        return {**dict(row), **{key: json.loads(row[key]) if row[key] else None for key in ("config", "grant", "pending")}}

    def configure(self, name: str, config: dict[str, Any]) -> None:
        if name not in PROVIDERS:
            raise GatewayError("Unknown connector")
        with self.provider_lock(name), self.connection() as conn:
            conn.execute("INSERT INTO providers VALUES (?, ?, NULL, NULL, ?) ON CONFLICT(name) DO UPDATE SET "
                         "config=excluded.config, grant=NULL, pending=NULL, generation=excluded.generation",
                         (name, canonical(config), secrets.token_hex(16)))
            self.audit(conn, "provider.configured", None, name, None)

    def share_claude(self, name: str, config: dict[str, Any]) -> None:
        if name not in PROVIDERS:
            raise GatewayError("Unknown connector")
        with self.provider_lock(name), self.connection() as conn:
            # This grant is an activation marker only. Source credentials remain in Claude's own file.
            conn.execute("INSERT INTO providers VALUES (?, ?, ?, NULL, ?) ON CONFLICT(name) DO UPDATE SET "
                         "config=excluded.config, grant=excluded.grant, pending=NULL, generation=excluded.generation",
                         (name, canonical(config), canonical({"shared": True}), secrets.token_hex(16)))
            self.audit(conn, "provider.shared_claude", None, name, None)

    def signout(self, name: str) -> None:
        with self.provider_lock(name), self.connection() as conn:
            if conn.execute("UPDATE providers SET grant=NULL, pending=NULL, generation=? WHERE name=?",
                            (secrets.token_hex(16), name)).rowcount != 1:
                raise GatewayError("Connector not configured")
            self.audit(conn, "provider.signed_out", None, name, None)

    def save_identity(self, name: str, field: str, value: dict[str, Any] | None) -> None:
        # Caller holds provider_lock for the whole OAuth exchange, refresh or signout operation.
        if field not in {"grant", "pending"}:
            raise ValueError("Invalid identity field")
        with self.connection() as conn:
            conn.execute(f"UPDATE providers SET {field}=? WHERE name=?",
                         (canonical(value) if value is not None else None, name))
