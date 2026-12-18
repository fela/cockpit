"""Pages keep their big inline images as files beside the database and get them back on every read (page_blobs.py)."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cockpit import db, page_blobs, store
from tests.conftest import PUBLIC_ORIGIN, World
from tests.test_api import add_item, add_page, agent_client, put_item


def payload(seed: str, size: int) -> str:
    """Base64 text of `size` made-up bytes, different for each seed."""
    block = hashlib.sha256(seed.encode()).digest()
    return base64.b64encode((block * (size // len(block) + 1))[:size]).decode()


BIG = payload("screenshot", 30_000)
OTHER = payload("diagram", 9_000)
SMALL = payload("icon", 600)


def page_html(*images: str) -> str:
    tags = "".join(f'<img alt="shot {number}" src="data:image/png;base64,{image}">\n' for number, image in enumerate(images))
    return f"<!doctype html><title>Report</title><h1>Report</h1>{tags}<p>The end.</p>"


def blob_files(world: World) -> set[str]:
    folder = world.db_path.parent / "page-blobs"
    return {path.name for path in folder.iterdir()} if folder.exists() else set()


def stored_row(world: World, page_id: int) -> tuple[str, list[str]]:
    conn = db.connect(world.db_path)
    try:
        html = conn.execute("SELECT html FROM item_pages WHERE id = ?", (page_id,)).fetchone()[0]
        digests = [row[0] for row in conn.execute("SELECT digest FROM page_blobs WHERE page_id = ? ORDER BY digest", (page_id,))]
    finally:
        conn.close()
    return html, digests


def read_page(world: World, page_id: int) -> str:
    conn = db.connect(world.db_path)
    try:
        return store.item_page(conn, page_id)["html"]
    finally:
        conn.close()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_a_page_s_big_images_go_to_files_and_every_read_gets_the_same_bytes_back(world: World, visitor: TestClient) -> None:
    item = put_item(world)
    html = page_html(BIG, SMALL, OTHER)
    added = add_page(world, item["id"], "app-pr", "Report", html)
    assert added.status_code == 200, added.text
    page = added.json()
    # The size is still the whole page's.
    assert page["size"] == len(html.encode())

    stored, digests = stored_row(world, page["id"])
    assert digests == sorted([sha(BIG), sha(OTHER)])
    assert blob_files(world) == {sha(BIG), sha(OTHER)}
    assert BIG not in stored and OTHER not in stored and SMALL in stored
    assert len(stored) < 2000
    assert (world.db_path.parent / "page-blobs" / sha(BIG)).read_text() == BIG

    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == html
    # The figure view wraps the page, so it carries the images rather than the page verbatim.
    figure = world.client.get(f"/pages/{page['id']}/figure").text
    assert BIG in figure and OTHER in figure and page_blobs.MARK not in figure
    assert read_page(world, page["id"]) == html

    # An update keeps the image it still shows and takes the new one.
    new = page_html(OTHER, payload("chart", 12_000)).replace("The end.", "The new end.")
    updated = agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": new},
                                      headers=world.agent("app-pr"))
    assert updated.status_code == 200, updated.text
    assert updated.json()["size"] == len(new.encode())
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == new
    assert stored_row(world, page["id"])[1] == sorted([sha(OTHER), sha(payload("chart", 12_000))])

    # Anyone with the public link gets the same bytes.
    revision = updated.json()["revision"]
    public = world.client.post(f"/api/item-pages/{page['id']}/public", json={"revision": revision}, headers=world.user()).json()
    served = visitor.get(public["public_url"].removeprefix(PUBLIC_ORIGIN))
    assert served.status_code == 200
    assert served.text == new

    # The same image on a second page is one file.
    second = add_page(world, item["id"], "app-pr", "Again", page_html(OTHER)).json()
    assert world.client.get(f"/api/item-pages/{second['id']}/html").text == page_html(OTHER)
    assert blob_files(world) == {sha(BIG), sha(OTHER), sha(payload("chart", 12_000))}

    # Removing a page drops its list of files with it.
    assert agent_client(world).delete(f"/api/item-pages/{second['id']}", headers=world.agent("app-pr")).status_code == 200
    assert stored_row(world, page["id"])[1] == sorted([sha(OTHER), sha(payload("chart", 12_000))])
    conn = db.connect(world.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM page_blobs WHERE page_id = ?", (second["id"],)).fetchone()[0] == 0
    finally:
        conn.close()


def test_the_user_s_long_added_text_keeps_its_big_inline_data_as_a_file(world: World) -> None:
    text = "Read this log\n" + "line\n" * 500 + f"data:image/png;base64,{BIG}\nlast line"
    [page] = add_item(world, text)["pages"]
    stored, digests = stored_row(world, page["id"])
    assert digests == [sha(BIG)] and BIG not in stored
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == store._text_page(text)


def test_a_page_without_big_inline_data_or_one_with_the_marker_is_stored_as_written(world: World) -> None:
    item = put_item(world)
    plain = page_html(SMALL) + "<p>" + "words " * 2000 + "</p>"
    page = add_page(world, item["id"], "app-pr", "Plain", plain).json()
    assert stored_row(world, page["id"]) == (plain, [])
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == plain

    # A page that already says the marker keeps every byte in the database, its images too.
    marked = page_html(BIG) + f"<p>{page_blobs.MARK}{sha(BIG)}</p>"
    page = add_page(world, item["id"], "app-pr", "Marked", marked).json()
    assert stored_row(world, page["id"]) == (marked, [])
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == marked
    assert blob_files(world) == set()


def test_a_missing_or_damaged_image_file_fails_the_read_loudly(world: World) -> None:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    path = world.db_path.parent / "page-blobs" / sha(BIG)
    path.write_text(BIG[:-4] + "AAAA")
    with pytest.raises(page_blobs.BrokenPage, match=f"page {page['id']}"):
        world.client.get(f"/pages/{page['id']}")
    path.unlink()
    with pytest.raises(page_blobs.BrokenPage, match="missing"):
        world.client.get(f"/pages/{page['id']}")
    with pytest.raises(page_blobs.BrokenPage):
        read_page(world, page["id"])


def put_old_page(conn: sqlite3.Connection, item_id: int, html: str) -> int:
    """A page as Cockpit stored it before page_blobs: the whole HTML in its row."""
    page_id = conn.execute(
        "INSERT INTO item_pages (item_id, title, html, size, created_at, updated_at, added_by)"
        " VALUES (?, 'Old', ?, ?, '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z', 'agent:app-pr')",
        (item_id, html, len(html.encode())),
    ).lastrowid
    assert page_id is not None
    return page_id


def old_pages(world: World) -> dict[int, str]:
    item = put_item(world)
    conn = db.connect(world.db_path)
    try:
        originals = [page_html(BIG), page_html(OTHER, BIG), page_html(SMALL), page_html(payload("third", 5000))]
        return {put_old_page(conn, item["id"], html): html for html in originals}
    finally:
        conn.close()


def page_states(world: World) -> dict[int, tuple]:
    conn = db.connect(world.db_path)
    try:
        return {row[0]: tuple(row) for row in conn.execute("SELECT id, revision, updated_at, size FROM item_pages")}
    finally:
        conn.close()


def test_the_move_takes_existing_pages_images_out_one_page_at_a_time_and_can_run_again(world: World) -> None:
    pages = old_pages(world)
    before = page_states(world)
    summary = page_blobs.move_existing(world.db_path)
    assert (summary["moved"], summary["skipped"]) == (3, 0)
    assert summary["bytes"] == len(BIG) * 2 + len(OTHER) + len(payload("third", 5000)) - 4 * (len(page_blobs.MARK) + 64)
    assert summary["files"] == 3
    assert page_states(world) == before  # the move is no edit: same revision, time and size
    for page_id, html in pages.items():
        assert read_page(world, page_id) == html
        assert world.client.get(f"/api/item-pages/{page_id}/html").text == html
    assert blob_files(world) == {sha(BIG), sha(OTHER), sha(payload("third", 5000))}

    again = page_blobs.move_existing(world.db_path)
    assert (again["moved"], again["skipped"], again["files"]) == (0, 0, 0)
    assert page_states(world) == before
    assert all(read_page(world, page_id) == html for page_id, html in pages.items())


def test_a_move_cut_off_halfway_carries_on_where_it_stopped(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = old_pages(world)
    prepared = page_blobs.prepared
    calls = []

    def stop_at_the_second(conn: sqlite3.Connection, html: str) -> tuple[str, dict[str, str]]:
        calls.append(html)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return prepared(conn, html)

    monkeypatch.setattr(page_blobs, "prepared", stop_at_the_second)
    with pytest.raises(KeyboardInterrupt):
        page_blobs.move_existing(world.db_path)
    monkeypatch.setattr(page_blobs, "prepared", prepared)
    first = min(pages)
    assert stored_row(world, first)[1] == [sha(BIG)]
    assert all(stored_row(world, page_id)[0] == pages[page_id] for page_id in pages if page_id != first)

    summary = page_blobs.move_existing(world.db_path)
    assert summary["moved"] == 2
    assert all(read_page(world, page_id) == html for page_id, html in pages.items())


def test_an_edit_during_the_move_wins(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = old_pages(world)
    first = min(pages)
    edited = page_html(payload("edited", 7000))
    prepared = page_blobs.prepared

    def edit_meanwhile(conn: sqlite3.Connection, html: str) -> tuple[str, dict[str, str]]:
        result = prepared(conn, html)
        if html == pages[first]:
            other = db.connect(world.db_path)
            try:
                store.update_item_page(other, first, "Edited", edited, "agent:app-pr")
            finally:
                other.close()
        return result

    monkeypatch.setattr(page_blobs, "prepared", edit_meanwhile)
    summary = page_blobs.move_existing(world.db_path)
    assert (summary["moved"], summary["skipped"]) == (2, 1)
    assert read_page(world, first) == edited
    assert stored_row(world, first)[1] == [sha(payload("edited", 7000))]
    monkeypatch.setattr(page_blobs, "prepared", prepared)
    assert page_blobs.move_existing(world.db_path)["moved"] == 0
    assert all(read_page(world, page_id) == html for page_id, html in pages.items() if page_id != first)


def test_putting_the_images_back_into_the_rows_undoes_the_move(world: World) -> None:
    pages = old_pages(world)
    page_blobs.move_existing(world.db_path)
    assert page_blobs.put_back(world.db_path) == 3
    for page_id, html in pages.items():
        assert stored_row(world, page_id) == (html, [])
        assert read_page(world, page_id) == html


def age_blob_files(world: World) -> None:
    """Make every image file older than the clean-up's grace for writes in progress."""
    past = time.time() - page_blobs.WRITING_SECONDS - 60
    for path in (world.db_path.parent / "page-blobs").iterdir():
        os.utime(path, (past, past))


def backup_to(world: World, folder: Path, name: str) -> Path:
    conn = db.connect(world.db_path)
    try:
        db.backup(conn, folder / name)
    finally:
        conn.close()
    return folder / name


def test_an_image_file_goes_once_neither_the_database_nor_a_kept_backup_uses_it(world: World, tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    old = backup_to(world, backups, "cockpit-2026-11-30.db")  # made before page_blobs had its table
    conn = db.connect(old)
    try:
        conn.execute("DROP TABLE page_blobs")
    finally:
        conn.close()
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    kept = backup_to(world, backups, "cockpit-2026-12-01.db")
    agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": page_html(OTHER)},
                            headers=world.agent("app-pr"))
    folder = world.db_path.parent / "page-blobs"
    leftover = folder / f"{sha(BIG)}.0123abcd.tmp"
    leftover.write_text("cut off")
    age_blob_files(world)
    fresh = folder / f"{sha(OTHER)}.4567cdef.tmp"
    fresh.write_text("being written")

    assert page_blobs.remove_unused(world.db_path, sorted(backups.glob("cockpit-*.db"))) == 1
    assert blob_files(world) == {sha(BIG), sha(OTHER), fresh.name}

    kept.unlink()
    assert page_blobs.remove_unused(world.db_path, sorted(backups.glob("cockpit-*.db"))) == 1
    assert blob_files(world) == {sha(OTHER), fresh.name}
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == page_html(OTHER)
    # Opening a backup to read it leaves no files beside it.
    assert sorted(path.name for path in backups.iterdir()) == ["cockpit-2026-11-30.db"]


def test_an_image_a_page_write_reuses_while_unused_files_go_survives(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": page_html(OTHER)},
                            headers=world.agent("app-pr"))
    age_blob_files(world)
    prepared = page_blobs.prepared

    def clean_up_meanwhile(conn: sqlite3.Connection, html: str) -> tuple[str, dict[str, str]]:
        result = prepared(conn, html)
        assert page_blobs.remove_unused(world.db_path, []) == 0
        return result

    # The write found BIG's old unused file, then the clean-up ran before the write's transaction.
    monkeypatch.setattr(page_blobs, "prepared", clean_up_meanwhile)
    again = add_page(world, item["id"], "app-pr", "Again", page_html(BIG)).json()
    monkeypatch.setattr(page_blobs, "prepared", prepared)
    assert world.client.get(f"/api/item-pages/{again['id']}/html").text == page_html(BIG)
    assert sha(BIG) in blob_files(world)


def test_an_image_file_a_page_write_just_wrote_survives_the_clean_up(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    item = put_item(world)
    fsync_folder = page_blobs._fsync_folder

    def clean_up_once_written(path: Path) -> None:
        fsync_folder(path)
        if path.name == page_blobs.FOLDER:
            assert page_blobs.remove_unused(world.db_path, []) == 0

    # The clean-up runs after the write put BIG's file in place and before it read the file back.
    monkeypatch.setattr(page_blobs, "_fsync_folder", clean_up_once_written)
    added = add_page(world, item["id"], "app-pr", "Report", page_html(BIG))
    monkeypatch.setattr(page_blobs, "_fsync_folder", fsync_folder)
    assert added.status_code == 200, added.text
    assert world.client.get(f"/api/item-pages/{added.json()['id']}/html").text == page_html(BIG)


def test_a_reused_image_file_the_clean_up_found_old_just_before_the_write_reused_it_survives(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": page_html(OTHER)},
                            headers=world.agent("app-pr"))
    age_blob_files(world)
    reused = world.db_path.parent / "page-blobs" / sha(BIG)
    save, unlink = page_blobs._save, Path.unlink
    aged_read, refreshed = threading.Event(), threading.Event()

    def unlink_after_the_refresh(path: Path, missing_ok: bool = False) -> None:
        if path == reused:
            aged_read.set()
            assert refreshed.wait(10)
        unlink(path, missing_ok)

    clean_up = threading.Thread(target=page_blobs.remove_unused, args=(world.db_path, []))

    def save_while_the_clean_up_removes(where: Path, payloads: dict[str, str]) -> int:
        if clean_up.ident is not None:
            return save(where, payloads)
        clean_up.start()
        assert aged_read.wait(10)
        written = save(where, payloads)
        refreshed.set()
        clean_up.join(10)
        return written

    # The clean-up reads the old file's age, the write refreshes it, then the clean-up removes it before the
    # write reads its files back.
    monkeypatch.setattr(Path, "unlink", unlink_after_the_refresh)
    monkeypatch.setattr(page_blobs, "_save", save_while_the_clean_up_removes)
    again = add_page(world, item["id"], "app-pr", "Again", page_html(BIG))
    monkeypatch.setattr(page_blobs, "_save", save)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert not clean_up.is_alive()
    assert again.status_code == 200, again.text
    assert world.client.get(f"/api/item-pages/{again.json()['id']}/html").text == page_html(BIG)


def test_the_clean_up_puts_the_database_s_log_on_disk_before_it_removes_a_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    # A commit that a power cut could still undo drops the page's last use of BIG.
    agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": page_html(OTHER)},
                            headers=world.agent("app-pr"))
    age_blob_files(world)
    events: list[str] = []
    opened: dict[int, str] = {}
    open_, fsync, unlink = os.open, os.fsync, Path.unlink

    def recorded_open(path: str | Path, flags: int, mode: int = 0o777) -> int:
        handle = open_(path, flags, mode)
        opened[handle] = str(path)
        return handle

    def recorded_fsync(handle: int) -> None:
        events.append(f"fsync {opened[handle]}")
        fsync(handle)

    def recorded_unlink(path: Path, missing_ok: bool = False) -> None:
        events.append(f"unlink {path}")
        unlink(path, missing_ok)

    monkeypatch.setattr(os, "open", recorded_open)
    monkeypatch.setattr(os, "fsync", recorded_fsync)
    monkeypatch.setattr(Path, "unlink", recorded_unlink)
    assert page_blobs.remove_unused(world.db_path, []) == 1
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "open", open_)
    removed = events.index(f"unlink {world.db_path.parent / 'page-blobs' / sha(BIG)}")
    assert f"fsync {world.db_path}-wal" in events[:removed]
    assert f"fsync {world.db_path.parent}" in events[:removed]


def test_the_daily_backup_removes_the_image_files_nothing_uses(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cockpit import config, server

    monkeypatch.setattr(config, "DB_PATH", world.db_path)
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "backups")
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", page_html(BIG)).json()
    agent_client(world).put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": page_html(OTHER)},
                            headers=world.agent("app-pr"))
    age_blob_files(world)
    server.backup_once()
    assert blob_files(world) == {sha(OTHER)}


def test_a_start_reclaims_the_database_s_free_pages_when_they_are_most_of_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cockpit import server

    path = tmp_path / "cockpit.db"
    conn = db.connect(path)
    conn.execute("CREATE TABLE filler (data BLOB)")
    conn.executemany("INSERT INTO filler VALUES (?)", [(os.urandom(100_000),) for _ in range(30)])
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("DELETE FROM filler WHERE rowid > 10")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    full = path.stat().st_size

    # Free pages under the size floor stay.
    monkeypatch.setattr(server, "RECLAIM_FREE_BYTES", 3_000_000)
    server.reclaim_free_space(path)
    assert path.stat().st_size == full

    monkeypatch.setattr(server, "RECLAIM_FREE_BYTES", 1_000_000)
    server.reclaim_free_space(path)
    assert path.stat().st_size < full / 2
    conn = db.connect(path)
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM filler").fetchone()[0] == 10
    # Free pages under 40 % of the file stay too.
    conn.execute("DELETE FROM filler WHERE rowid > 7")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    smaller = path.stat().st_size
    monkeypatch.setattr(server, "RECLAIM_FREE_BYTES", 100_000)
    server.reclaim_free_space(path)
    assert path.stat().st_size == smaller
