"""Read-only page assembly, isolated from the server's background transcript parsers."""

from __future__ import annotations

import logging
import multiprocessing
import queue
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from logging.handlers import QueueHandler
from pathlib import Path
from typing import Any

from cockpit import config, parts, sessions, store

log = logging.getLogger(__name__)

STOP_SECONDS = 2
READ_SECONDS = 30


@dataclass
class View:
    state: dict[str, Any]
    usages: dict[str, sessions.Usage]
    # What each of the parts' page fields gave, in their order.
    part_fields: list[dict[str, Any]]


class ReadTimeout(Exception):
    """A page worker did not finish within the request's time limit."""


Reader = Callable[[Path, str, list[sessions.Session], list[str], Path, set[int], list[parts.PageFields]], View]


BoardReader = Callable[[Path, list[sessions.Session], datetime], list[dict[str, Any]]]


def _read_only(db_path: Path) -> sqlite3.Connection:
    # Requests retain their own write connection. Workers can only read the database.
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def read(
    db_path: Path, me: str, listing: list[sessions.Session], warnings: list[str], checkouts: Path, opened: set[int],
    page_fields: list[parts.PageFields],
) -> View:
    conn = _read_only(db_path)
    try:
        state = store.page_state(conn, me, listing, warnings, checkouts, opened)
        now = datetime.now(UTC)
        part_fields = [fields(conn, now) for fields in page_fields]
    finally:
        conn.close()
    usages = sessions.transcript_usages(list(dict.fromkeys(
        [row["session_id"] for row in state["sessions"] if row.get("provider") != "codex"]
        + [target["session_id"] for target in store.step_targets(state) if target["provider"] != "codex"]
    )))
    return View(state, usages, part_fields)


def _read_in_worker(
    db_path: Path, me: str, listing: list[sessions.Session], warnings: list[str], checkouts: Path, opened: set[int],
    page_fields: list[parts.PageFields],
) -> View:
    # The server rewrites the setup when the user changes their time zone; reading it again costs about a millisecond.
    config.setup.cache_clear()
    return read(db_path, me, listing, warnings, checkouts, opened, page_fields)


def board(db_path: Path, listing: list[sessions.Session], now: datetime) -> list[dict[str, Any]]:
    """The items of the page as the sweeper sees them, for the wake poll's stall check (sweeper.note_stalls)."""
    conn = _read_only(db_path)
    try:
        return store.sweep_state(conn, listing, now)["items"]
    finally:
        conn.close()


def _board_in_worker(db_path: Path, listing: list[sessions.Session], now: datetime) -> list[dict[str, Any]]:
    config.setup.cache_clear()
    return board(db_path, listing, now)


def _configure(setup_path: Path, package: str, projects: Path, logs: multiprocessing.Queue) -> None:
    config.SETUP_PATH = setup_path
    parts.PACKAGE = package
    sessions.PROJECTS_DIR = projects
    root = logging.getLogger()
    root.addHandler(QueueHandler(logs))
    root.setLevel(logging.INFO)


class _ServerLog:
    """Logs each record the workers send through the server's logger of the same name, on a thread of its own.

    Stopping never writes to the queue, so a worker killed while writing to it cannot hold the server's shutdown."""

    def __init__(self, records: multiprocessing.Queue) -> None:
        self.records = records
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="page worker logs", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while True:
            try:
                record = self.records.get(timeout=0.5)
            except queue.Empty:
                if self.stopping.is_set():
                    return
                continue
            logging.getLogger(record.name).handle(record)

    def stop(self) -> None:
        self.stopping.set()
        self.thread.join(timeout=STOP_SECONDS)
        if self.thread.is_alive():
            log.error("page worker logs were still arriving %s s after the server began to stop; the rest are lost",
                      STOP_SECONDS)


def _log_failed_warm_up(future: Future[Any]) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.error("warming a page worker failed", exc_info=future.exception())


class Pool:
    def __init__(self, setup_path: Path, package: str, projects: Path) -> None:
        context = multiprocessing.get_context("spawn")
        records = context.Queue()
        # This also logs what a worker records after its read timed out or failed.
        self.server_log = _ServerLog(records)
        self.executor = ProcessPoolExecutor(
            max_workers=2, mp_context=context, initializer=_configure,
            initargs=(setup_path, package, projects, records),
        )

    def read(
        self, db_path: Path, me: str, listing: list[sessions.Session], warnings: list[str], checkouts: Path,
        opened: set[int], page_fields: list[parts.PageFields],
    ) -> View:
        return self._wait(self.executor.submit(
            _read_in_worker, db_path, me, listing, warnings, checkouts, opened, page_fields))

    def board(self, db_path: Path, listing: list[sessions.Session], now: datetime) -> list[dict[str, Any]]:
        """`board` in a worker: reading it holds the server's interpreter lock, which the wake poll would otherwise
        take from page refreshes every sweeper.WAKE_POLL_SECONDS."""
        return self._wait(self.executor.submit(_board_in_worker, db_path, listing, now))

    def warm(self, db_path: Path, checkouts: Path, page_fields: list[parts.PageFields]) -> list[Future[Any]]:
        """Start both workers with a build each, so the first pages after a restart skip the workers' imports and
        first-build costs. Returns at once; a failed warm-up is logged."""
        futures = [self.executor.submit(_read_in_worker, db_path, "cockpit", [], [], checkouts, set(), page_fields)
                   for _ in range(2)]
        for future in futures:
            future.add_done_callback(_log_failed_warm_up)
        return futures

    def _wait(self, future: Future[Any]) -> Any:
        try:
            return future.result(timeout=READ_SECONDS)
        except TimeoutError as exc:
            # A worker can also raise TimeoutError itself; preserve that failure rather than calling it a slow read.
            if future.done():
                return future.result()
            future.cancel()
            raise ReadTimeout(f"building the page took longer than {READ_SECONDS} seconds; try again") from exc

    def stop(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.server_log.stop()
