"""Stopping the programs a finished Claude session left running, such as a preview server started with `nohup … &`.

Claude Code puts the session's id in the environment of every command its Bash tool runs (CLAUDE_CODE_SESSION_ID),
and each program inherits it from the one that started it. Such a program outlives the session when it detached.
Once the session no longer runs, every Cockpit item it belongs to is done or archived and no open step targets it,
Cockpit stops it; previews for open tasks stay up. A program a running Claude agent or Claude's daemon started is
never one: another session that inherited the id runs it (with its MCP servers, say). Nor is a tmux or screen server,
or anything inside it: a server a Claude command started carries the id, yet holds every session on it, the user's own
ones too. A helper every session shares, such as cockpit-offload's ssh connection, is started without the id."""

from __future__ import annotations

import logging
import os
import re
import select
import signal
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from cockpit import parts, store
from cockpit.resources import AGENT, ENV_SESSION, TERMINAL, kind_of, parse_stat
from cockpit.sessions import Session

log = logging.getLogger(__name__)

# How long a program has to exit after SIGTERM before it gets SIGKILL.
GRACE_SECONDS = 5.0
# screen's server names itself after the program it ran, in capitals: SCREEN, or SCREEN-4.9.1 for screen-4.9.1.
SCREEN_SERVER = re.compile(rb"SCREEN(?:-[0-9.]+)?")


@dataclass(frozen=True)
class Program:
    pid: int
    ppid: int
    session: str  # the CLAUDE_CODE_SESSION_ID in its environment, or ''
    # Holds work beyond any one task: a Claude agent, the terminal that hosts one, Claude's background daemon, or a
    # tmux or screen server.
    host: bool


def scan(proc: Path, uid: int) -> dict[int, Program]:
    """The user's programs, by pid. One that exits during the scan is left out, as is one that shuts out its owner,
    except for its environment: that one counts as carrying no session."""
    found: dict[int, Program] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            stat = parse_stat((entry / "stat").read_bytes().decode(errors="replace"))
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        try:
            environ = (entry / "environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:  # a set-group-id program, such as some screen servers, still holds what runs in it
            environ = b""
        session = ENV_SESSION.search(environ)
        cmd = b" ".join(argv).decode(errors="replace").strip()
        found[int(entry.name)] = Program(
            pid=int(entry.name), ppid=stat.ppid, session=session.group(1).decode() if session else "",
            host=kind_of(stat.comm, cmd) in (AGENT, TERMINAL, "Claude background daemon")
            or stat.comm == "tmux: server" or SCREEN_SERVER.fullmatch(os.path.basename(argv[0])) is not None,
        )
    return found


def finished(conn: sqlite3.Connection, listed: list[Session], session_ids: set[str]) -> set[str]:
    """Those of `session_ids` that are listed Claude sessions with no process, held by Cockpit items that are all
    done or archived, and that no open step targets. A session no item holds, or one missing from the listing, is not
    Cockpit's to judge."""
    by_id = {session.session_id: session for session in listed}
    ended: set[str] = set()
    for session_id in session_ids:
        session = by_id.get(session_id)
        if session is None or session.provider != "claude" or session.alive or parts.is_standing(session_id):
            continue
        items = conn.execute(
            "SELECT i.archived, i.stage FROM items i, json_each(i.sessions) s WHERE s.value = ?", (session_id,)
        ).fetchall()
        if (
            items and all(archived or stage == "done" for archived, stage in items)
            and not store.other_open_steps(conn, session_id, 0)
        ):
            ended.add(session_id)
    return ended


def left_by(programs: dict[int, Program], ended: set[str], own_pid: int) -> dict[str, list[int]]:
    """The pids of the programs each of the `ended` sessions left running: ones whose environment names it and that
    no host, nor Cockpit itself (`own_pid`), started."""
    left: dict[str, list[int]] = {}
    for prog in programs.values():
        if prog.session not in ended:
            continue
        at: Program | None = prog
        while at is not None and not at.host and at.pid != own_pid:
            at = programs.get(at.ppid)
        if at is None:
            left.setdefault(prog.session, []).append(prog.pid)
    return left


def due(conn: sqlite3.Connection, listed: list[Session], proc: Path) -> dict[str, list[int]]:
    """The programs to stop now, by the session that left them."""
    programs = scan(proc, os.getuid())
    ended = finished(conn, listed, {prog.session for prog in programs.values() if prog.session})
    return left_by(programs, ended, os.getpid())


def stop(left: dict[str, list[int]], proc: Path) -> None:
    """SIGTERM each program, then SIGKILL the ones still running after GRACE_SECONDS. A program is signalled through a
    pidfd only while its environment still names the session, so a pid reused meanwhile by a program without the session's exact id is left alone."""
    held: list[tuple[str, int, int]] = []
    try:
        for session_id, pids in left.items():
            for pid in pids:
                try:
                    fd = os.pidfd_open(pid)
                except ProcessLookupError:
                    continue
                held.append((session_id, pid, fd))
                try:
                    found = ENV_SESSION.search((proc / str(pid) / "environ").read_bytes())
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    found = None
                if found is None or found.group(1).decode() != session_id:
                    held.pop()
                    os.close(fd)
                    continue
                try:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                except ProcessLookupError:
                    held.pop()
                    os.close(fd)
        _wait_then_kill(held)
    finally:
        for _, _, fd in held:
            os.close(fd)


def _wait_then_kill(held: list[tuple[str, int, int]]) -> None:
    poller = select.poll()
    for _, _, fd in held:
        poller.register(fd, select.POLLIN)
    gone: set[int] = set()
    deadline = time.monotonic() + GRACE_SECONDS
    while len(gone) < len(held) and (left_s := deadline - time.monotonic()) > 0:
        for fd, _ in poller.poll(left_s * 1000):
            poller.unregister(fd)
            gone.add(fd)
    for session_id, pid, fd in held:
        if fd not in gone:
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            log.warning("killed pid %d, which session %s left running, after it ignored SIGTERM", pid, session_id)
        else:
            log.info("stopped pid %d, which finished session %s left running", pid, session_id)
