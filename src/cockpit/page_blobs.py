"""Pages keep their big inline images as files beside the database (SPEC API-3, TECH "Page images").

A page is HTML an agent wrote, served in a sandbox that cannot fetch from Cockpit, so its screenshots travel inside
it as base64 `data:` URIs. The database keeps the page with each long base64 payload replaced by MARK and the
payload's SHA-256; the payload itself is a file of that name in the `page-blobs` folder next to the database, and
`page_blobs` lists the files each page uses. Every read puts the payloads back, so the HTML read is the HTML
written, byte for byte.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from cockpit import config, db

log = logging.getLogger(__name__)

MARK = "cockpit-blob:"
# A payload this long or longer goes to a file; a small icon stays in the page.
MIN_CHARS = 4096
INLINE = re.compile(rf";base64,([A-Za-z0-9+/]{{{MIN_CHARS},}}={{0,2}})")
STORED = re.compile(rf"{re.escape(MARK)}([0-9a-f]{{64}})")
FOLDER = "page-blobs"
DIGEST_NAME = re.compile(r"[0-9a-f]{64}")
# A write puts its files in place before the transaction that records them, and a file cut off mid-write by a stop
# keeps its temporary name; the clean-up leaves files younger than this alone.
WRITING_SECONDS = 3600


class BrokenPage(Exception):
    """A page names an image file that is missing or does not hold what its name says."""


def folder(conn: sqlite3.Connection) -> Path:
    """The folder beside the connection's database file, so a copy of the database looks beside the copy."""
    return Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent / FOLDER


def _split(html: str) -> tuple[str, dict[str, str]]:
    """The HTML with each long base64 payload named by its digest instead, and the payloads by digest. A page that
    already says MARK stays whole, since its own text could pass for a name."""
    if MARK in html:
        return html, {}
    payloads: dict[str, str] = {}

    def named(found: re.Match[str]) -> str:
        digest = hashlib.sha256(found[1].encode("ascii")).hexdigest()
        payloads[digest] = found[1]
        return f";base64,{MARK}{digest}"

    return INLINE.sub(named, html), payloads


def _joined(stored: str, payload: Callable[[str], str]) -> str:
    return STORED.sub(lambda found: payload(found[1]), stored)


def _fsync_folder(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _save(where: Path, payloads: dict[str, str]) -> int:
    """Write each payload whose file is missing, on disk before it takes its name. Returns how many it wrote."""
    written = 0
    for digest, payload in payloads.items():
        target = where / digest
        try:
            # A reused file counts as new again, so the clean-up leaves it to this write.
            os.utime(target)
            continue
        except FileNotFoundError:
            pass
        if not where.exists():
            where.mkdir(mode=0o700)
            _fsync_folder(where.parent)
        partial = where / f"{digest}.{uuid.uuid4().hex[:8]}.tmp"
        handle = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(handle, payload.encode("ascii"))
            os.fsync(handle)
        finally:
            os.close(handle)
        os.replace(partial, target)
        _fsync_folder(where)
        written += 1
    return written


def prepared(conn: sqlite3.Connection, html: str) -> tuple[str, dict[str, str]]:
    """What a writer stores for `html`, and the payloads it took out, already in their files. Call it before the
    write's transaction, and `keep` inside it. The HTML read back from the files must be `html` exactly; if it is not,
    the page is stored whole and the error logged."""
    stored, payloads = _split(html)
    if not payloads:
        return html, {}
    where = folder(conn)
    _save(where, payloads)

    def read_back(digest: str) -> bytes:
        try:
            return (where / digest).read_bytes()
        except FileNotFoundError:
            # The clean-up read a reused file's age before `_save` refreshed it and removed it after. It has passed
            # that file, and the one written again is new, so it stays until `keep` records it.
            _save(where, {digest: payloads[digest]})
            return (where / digest).read_bytes()

    if _joined(stored, lambda digest: read_back(digest).decode("latin-1")) != html:
        log.error("a page's HTML did not come back byte for byte from its image files in %s; stored it whole", where)
        return html, {}
    return stored, payloads


def keep(conn: sqlite3.Connection, page_id: int, payloads: dict[str, str]) -> None:
    """Inside the write's transaction: record the files page `page_id` uses now, writing again any the clean-up
    removed since `prepared`. The clean-up runs in a write transaction too, so it cannot remove them before this
    commits."""
    _save(folder(conn), payloads)
    conn.execute("DELETE FROM page_blobs WHERE page_id = ?", (page_id,))
    conn.executemany("INSERT INTO page_blobs (page_id, digest) VALUES (?, ?)", [(page_id, digest) for digest in payloads])


def restored(conn: sqlite3.Connection, page_id: int, stored: str) -> str:
    """Page `page_id`'s HTML as written, from `stored`, its row's HTML."""
    digests = {row[0] for row in conn.execute("SELECT digest FROM page_blobs WHERE page_id = ?", (page_id,))}
    if not digests:
        return stored
    where = folder(conn)

    def payload(digest: str) -> str:
        if digest not in digests:
            raise BrokenPage(f"page {page_id} names image file {digest}, which its list of files lacks")
        try:
            content = (where / digest).read_bytes()
        except FileNotFoundError as missing:
            raise BrokenPage(f"page {page_id} uses image file {where / digest}, which is missing") from missing
        if hashlib.sha256(content).hexdigest() != digest:
            raise BrokenPage(f"page {page_id} uses image file {where / digest}, which does not hold what it named")
        return content.decode("ascii")

    return _joined(stored, payload)


def move_existing(db_path: Path) -> dict[str, float]:
    """Take the big images out of the pages stored whole before this module, one page per transaction. A page edited
    since it was read keeps the edit, which stored its images already. Run again, it moves what is left."""
    conn = db.connect(db_path)
    try:
        # SQLite folds its log into the database after a commit, once other writers may go on; done here instead, it
        # stays out of the longest transaction measured.
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        candidates = [row[0] for row in conn.execute(
            "SELECT id FROM item_pages INDEXED BY item_pages_metadata WHERE size >= ?"
            " AND id NOT IN (SELECT page_id FROM page_blobs) ORDER BY id", (MIN_CHARS,)
        )]
        where = folder(conn)
        existing = {path.name for path in where.iterdir()} if where.exists() else set()
        moved_digests: set[str] = set()
        summary = {"moved": 0, "skipped": 0, "bytes": 0, "files": 0, "longest_ms": 0.0}
        started = time.monotonic()
        for number, page_id in enumerate(candidates, start=1):
            found = conn.execute(
                "SELECT html, revision, created_at FROM item_pages WHERE id = ?", (page_id,)
            ).fetchone()
            if found is None:
                continue
            stored, payloads = prepared(conn, found["html"])
            if not payloads:
                continue
            began = time.monotonic()
            with db.transaction(conn):
                # The time it was made too, since a removed page's id can come back on a new page.
                changed = conn.execute(
                    "UPDATE item_pages SET html = ? WHERE id = ? AND revision = ? AND created_at = ?",
                    (stored, page_id, found["revision"], found["created_at"]),
                ).rowcount
                if changed:
                    keep(conn, page_id, payloads)
            summary["longest_ms"] = max(summary["longest_ms"], (time.monotonic() - began) * 1000)
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            if changed:
                summary["moved"] += 1
                summary["bytes"] += len(found["html"]) - len(stored)
                moved_digests.update(payloads)
            else:
                summary["skipped"] += 1
            if number % 50 == 0:
                log.info("moving page images to files: %d of %d pages looked at", number, len(candidates))
        summary["seconds"] = time.monotonic() - started
        summary["files"] = len(moved_digests - existing)
        log.info(
            "moved the images of %d pages to files: %d bytes out of the database, %d new files, %d pages edited meanwhile"
            " left to their edit, longest transaction %.1f ms, %.1f s in all",
            summary["moved"], summary["bytes"], summary["files"], summary["skipped"], summary["longest_ms"],
            summary["seconds"],
        )
        return summary
    finally:
        conn.close()


def remove_unused(db_path: Path, backups: list[Path]) -> int:
    """Remove the image files neither the database nor any of `backups` uses, and temporary files a stop cut off,
    once they are older than WRITING_SECONDS. Returns how many files it removed. Runs in a write transaction, so a
    page write that reuses a file waits, and puts the database's log on disk before removing any file."""
    conn = db.connect(db_path)
    try:
        where = folder(conn)
        if not where.exists():
            return 0
        kept: set[str] = set()
        for backup in backups:
            copy = sqlite3.connect(f"file:{backup}?mode=ro&immutable=1", uri=True)
            try:
                if copy.execute("SELECT 1 FROM sqlite_master WHERE name = 'page_blobs'").fetchone():
                    kept.update(row[0] for row in copy.execute("SELECT DISTINCT digest FROM page_blobs"))
            finally:
                copy.close()
        removed = 0
        with db.transaction(conn):
            kept.update(row[0] for row in conn.execute("SELECT DISTINCT digest FROM page_blobs"))
            # With synchronous = NORMAL a power cut can undo the last commits, bringing back a page's use of a file
            # removed here. The write lock keeps new commits out, so putting the log on disk now makes every commit
            # read above last. SQLite refuses a checkpoint inside a write transaction, hence the fsync of its log.
            log_file = os.open(f"{db_path}-wal", os.O_RDONLY)
            try:
                os.fsync(log_file)
            finally:
                os.close(log_file)
            _fsync_folder(Path(db_path).parent)
            for path in where.iterdir():
                unused = DIGEST_NAME.fullmatch(path.name) is not None and path.name not in kept
                if (unused or path.name.endswith(".tmp")) and time.time() - path.stat().st_mtime > WRITING_SECONDS:
                    path.unlink()
                    removed += 1
        log.info("removed %d unused page image files", removed)
        return removed
    finally:
        conn.close()


def put_back(db_path: Path) -> int:
    """Put every page's images back into its row, so a build from before this module reads whole pages: the way back
    from it, run with Cockpit stopped. Returns how many pages it changed."""
    conn = db.connect(db_path)
    try:
        page_ids = [row[0] for row in conn.execute("SELECT DISTINCT page_id FROM page_blobs ORDER BY page_id")]
        for page_id in page_ids:
            with db.transaction(conn):
                stored = conn.execute("SELECT html FROM item_pages WHERE id = ?", (page_id,)).fetchone()[0]
                conn.execute("UPDATE item_pages SET html = ? WHERE id = ?", (restored(conn, page_id, stored), page_id))
                conn.execute("DELETE FROM page_blobs WHERE page_id = ?", (page_id,))
        return len(page_ids)
    finally:
        conn.close()


def main() -> None:
    """`python -m cockpit.page_blobs put-back`: see put_back."""
    if sys.argv[1:] != ["put-back"]:
        raise SystemExit("usage: python -m cockpit.page_blobs put-back   (with Cockpit stopped)")
    print(f"put the images back into {put_back(config.DB_PATH)} pages in {config.DB_PATH}")


if __name__ == "__main__":
    main()
