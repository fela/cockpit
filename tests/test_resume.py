from __future__ import annotations

import itertools
import json
import logging
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from cockpit import codex, resume, spend, spend_worker
from tests import test_codex
from tests.test_codex import CHILD, child_meta, count, meta, rollout
from tests.test_codex import NOW as CODEX_NOW
from tests.test_codex import SESSION as CODEX_SESSION
from tests.test_spend import COPY, NOW, SESSION, call, prompt, subagent, transcript, usage
from tests.test_spend_worker import wait_ready


def claude_projects(tmp_path: Path) -> Path:
    projects = tmp_path / "projects"
    transcript(projects, SESSION, [prompt(0, "Start"), call("reply", 1, usage(fresh=1000, write_5m=500, output=200))])
    transcript(projects, COPY, [prompt(0, "Start"), call("reply", 1, usage(fresh=1000, write_5m=500, output=200))])
    subagent(projects, SESSION, "helper", [call("helper-reply", 2, usage(fresh=500, output=50))])
    return projects


def claude_views(index: spend.SpendIndex) -> tuple:
    summary = index.summary(NOW - timedelta(days=7)) | {"ready_at": None}
    return summary, index.per_session(NOW), index.caches(), index.hours(NOW - timedelta(days=1)), index.latest_models()


def resumed(projects: Path, saved: Path) -> spend.SpendIndex:
    index = spend.SpendIndex(projects)
    index.load(saved, NOW)
    index.refresh(NOW)
    return index


def test_a_resumed_claude_count_reads_only_what_was_appended_and_counts_as_a_fresh_one(tmp_path: Path, monkeypatch) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    transcript(projects, SESSION, [prompt(5, "Next"), call("next", 6, usage(read=1500, output=100))])
    read = []
    lines = spend.SpendIndex._lines

    def watched(self, path, known, handle):
        read.append(path)
        lines(self, path, known, handle)

    monkeypatch.setattr(spend.SpendIndex, "_lines", watched)
    index = resumed(projects, saved)
    assert read == [projects / "-home-sam-dev-app" / f"{SESSION}.jsonl"]
    fresh = spend.SpendIndex(projects)
    fresh.refresh(NOW)
    assert index._files == fresh._files
    assert index._seen == fresh._seen
    assert claude_views(index) == claude_views(fresh)
    assert index.per_session(NOW)[SESSION]["calls"] == 2


def test_a_resumed_claude_count_drops_transcripts_gone_or_older_than_the_horizon(tmp_path: Path, caplog) -> None:
    projects, saved = tmp_path / "projects", tmp_path / "claude-use.pickle"
    kept = transcript(projects, SESSION, [prompt(0, "Start"), call("kept", 1, usage(output=10))])
    old = transcript(projects, COPY, [prompt(0, "Start"), call("old", 1, usage(output=10))])
    gone = subagent(projects, SESSION, "helper", [call("gone", 2, usage(output=10))])
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    gone.unlink()
    stale = (NOW - timedelta(days=spend.HORIZON_DAYS + 1)).timestamp()
    os.utime(old, (stale, stale))
    index = spend.SpendIndex(projects)
    with caplog.at_level(logging.INFO):
        index.load(saved, NOW)
    assert list(index._files) == [kept]
    assert set(index._seen) == {"kept"}
    assert "1 of 3 transcripts kept" in caplog.text


def test_a_resumed_claude_count_counts_again_the_replies_of_a_deleted_transcript_its_copy_repeats(tmp_path: Path) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    counted_by = before._seen["reply"][1]
    original = next(path for path, known in before._files.items() if known is counted_by)
    original.unlink()
    index = resumed(projects, saved)
    fresh = spend.SpendIndex(projects)
    fresh.refresh(NOW)
    assert index._seen.keys() == fresh._seen.keys()
    assert claude_views(index) == claude_views(fresh)


@pytest.mark.parametrize("deleted", range(3))
@pytest.mark.parametrize("outputs", itertools.product((100, 150), repeat=3))
def test_a_resumed_claude_count_matches_a_fresh_one_when_one_of_three_copies_of_a_reply_is_deleted(
    tmp_path: Path, outputs: tuple[int, int, int], deleted: int
) -> None:
    """Three transcripts hold one reply: the first one read counts its call and input, a later one with more output
    counts the output it adds. Every order of reading and every deleted copy gives a fresh count's totals."""
    projects, saved = tmp_path / "projects", tmp_path / "claude-use.pickle"
    sessions = [SESSION, COPY, "55555555-5555-4555-8555-555555555555"]
    paths = [transcript(projects, session, [prompt(0, "Start"), call("reply", 1, usage(fresh=1000, output=output))])
             for session, output in zip(sessions, outputs)]
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    paths[deleted].unlink()
    index = resumed(projects, saved)
    fresh = spend.SpendIndex(projects)
    fresh.refresh(NOW)
    assert index._seen.keys() == fresh._seen.keys()
    assert claude_views(index) == claude_views(fresh)


def test_a_resumed_claude_count_names_its_unpriced_models_again(tmp_path: Path, caplog) -> None:
    projects, saved = tmp_path / "projects", tmp_path / "claude-use.pickle"
    transcript(projects, SESSION, [prompt(0, "Start"), call("reply", 1, usage(output=10), model="claude-x-9")])
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        index = resumed(projects, saved)
    assert "no price for Claude model 'claude-x-9'" in caplog.text
    assert index.summary(NOW - timedelta(days=7))["unpriced_models"] == ["claude-x-9"]


@pytest.mark.parametrize(("damage", "level", "message"), [
    (lambda path: path.write_bytes(path.read_bytes()[:-20]), logging.ERROR, "does not load; counting it all again"),
    (lambda path: path.write_bytes(b"other code\n" + path.read_bytes().split(b"\n", 1)[1]), logging.INFO,
     "was counted by other code; counting it all again"),
    (lambda path: path.unlink(), logging.INFO, "no Claude use saved"),
])
def test_a_saved_count_that_does_not_fit_is_logged_and_everything_is_counted(tmp_path: Path, caplog, damage, level, message) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    damage(saved)
    with caplog.at_level(logging.INFO):
        index = resumed(projects, saved)
    assert [record.levelno for record in caplog.records if message in record.getMessage()] == [level]
    assert index._files == before._files


def test_a_failed_save_keeps_the_last_saved_count(tmp_path: Path) -> None:
    saved = tmp_path / "claude-use.pickle"
    resume.save(saved, {"read": 1})
    with pytest.raises(AttributeError):
        resume.save(saved, {"read": lambda: 2})
    assert resume.load(saved, "Claude") == {"read": 1}
    assert [path.name for path in tmp_path.iterdir()] == ["claude-use.pickle"]


def test_the_worker_resumes_and_hands_the_page_every_saved_transcript(tmp_path: Path, caplog) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    expected = spend.SpendIndex(projects)
    expected.refresh(NOW)
    expected.save(saved)
    actual = spend.SpendIndex(projects)
    with caplog.at_level(logging.INFO):
        worker = spend_worker.start(actual, saved)
        try:
            wait_ready(actual)
        finally:
            worker.stop()
    # Nothing changed since the save, so the page has the transcripts only from what was loaded.
    assert "Claude use resumes from" in caplog.text
    assert actual._files == expected._files
    assert claude_views(actual) == claude_views(expected)


def test_the_worker_saves_after_its_first_count(tmp_path: Path) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    actual = spend.SpendIndex(projects)
    worker = spend_worker.start(actual, saved)
    try:
        wait_ready(actual)
        until = time.monotonic() + 10
        while not saved.exists() and time.monotonic() < until:
            time.sleep(0.01)
    finally:
        worker.stop()
    index = spend.SpendIndex(projects)
    index.load(saved, NOW)
    assert index._files == actual._files


class _Output:
    def __init__(self) -> None:
        self.sent: list = []

    def send(self, message) -> None:
        self.sent.append(message)

    def close(self) -> None:
        pass


class _Stop(BaseException):
    pass


def _rounds(monkeypatch, change, saved: bool) -> list[str]:
    """Let a refresh loop run four rounds with no wait between saves, calling `change` after the second, and
    collect what it saves. `saved` is what each save reports: whether it worked."""
    saves: list[str] = []
    slept = 0

    def save_timed(save, path, what) -> bool:
        saves.append(what)
        return saved

    def sleep(seconds):
        nonlocal slept
        slept += 1
        if slept == 2:
            change()
        if slept == 4:
            raise _Stop

    monkeypatch.setattr(spend, "SAVE_SECONDS", 0)
    monkeypatch.setattr(spend, "save_timed", save_timed)
    monkeypatch.setattr(time, "sleep", sleep)
    return saves


def test_the_worker_saves_again_only_after_its_count_changed(tmp_path: Path, monkeypatch) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    saves = _rounds(
        monkeypatch, lambda: transcript(projects, SESSION, [call("later", 3, usage(fresh=10, output=5))]), saved=True
    )
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    try:
        with pytest.raises(_Stop):
            spend_worker._run(projects, saved, _Output())
    finally:
        root.handlers, root.level = handlers, level
    assert saves == ["Claude", "Claude"]


def test_codex_counting_saves_again_only_after_its_count_changed(tmp_path: Path, monkeypatch) -> None:
    home = codex_home(tmp_path)
    saves = _rounds(monkeypatch, lambda: rollout(home, CHILD, [count(2, 300, 0, 0, used=13.0)]), saved=True)
    with pytest.raises(_Stop):
        spend.refresh_codex_forever(codex.CodexIndex((home,)), tmp_path / "codex-use.pickle")
    assert saves == ["Codex", "Codex"]


def test_codex_counting_tries_a_failed_save_again_without_a_change(tmp_path: Path, monkeypatch) -> None:
    home = codex_home(tmp_path)
    saves = _rounds(monkeypatch, lambda: None, saved=False)
    with pytest.raises(_Stop):
        spend.refresh_codex_forever(codex.CodexIndex((home,)), tmp_path / "codex-use.pickle")
    assert saves == ["Codex"] * 4


def codex_home(tmp_path: Path) -> Path:
    home = tmp_path / "codex"
    rollout(home, CODEX_SESSION, [meta(5, "exec"), count(5, 100, 0, 0, used=10.0), count(4, 400, 0, 0, used=10.0)])
    rollout(home, CHILD, [child_meta(4), count(3.5, 100, 0, 0, used=12.0)])
    return home


def codex_views(index: codex.CodexIndex) -> tuple:
    since = CODEX_NOW - timedelta(days=1)
    return index.summary(since, CODEX_NOW, []), index.hours(since, []), index.caches(), index.weeks(CODEX_NOW)


def test_a_resumed_codex_count_reads_only_what_was_appended_and_counts_as_a_fresh_one(tmp_path: Path) -> None:
    home, saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    test_codex.indexed(home).save(saved)
    rollout(home, CHILD, [count(2, 300, 0, 0, used=13.0)])
    index = codex.CodexIndex((home,))
    index.load(saved, CODEX_NOW)
    index.refresh(CODEX_NOW)
    fresh = test_codex.indexed(home)
    assert index.accounts[0]._files == fresh.accounts[0]._files
    assert codex_views(index) == codex_views(fresh)
    assert index.summary(CODEX_NOW - timedelta(days=1), CODEX_NOW, [])["week_percent"] == 3.0


def test_a_resumed_codex_count_drops_files_gone_or_older_than_the_horizon_with_their_readings(tmp_path: Path) -> None:
    home, saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    test_codex.indexed(home).save(saved)
    child = next(path for path in home.glob("sessions/**/*.jsonl") if CHILD in path.name)
    stale = (CODEX_NOW - timedelta(days=codex.HORIZON_DAYS + 1)).timestamp()
    os.utime(child, (stale, stale))
    index = codex.CodexIndex((home,))
    index.load(saved, CODEX_NOW)
    index.refresh(CODEX_NOW)
    fresh = test_codex.indexed(home)
    assert [session.session_id for session in index.accounts[0]._files.values()] == [CODEX_SESSION]
    assert codex_views(index) == codex_views(fresh)


def test_a_codex_folder_the_save_does_not_hold_counts_everything(tmp_path: Path, caplog) -> None:
    home, saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    codex.CodexIndex(()).save(saved)
    index = codex.CodexIndex((home,))
    with caplog.at_level(logging.INFO):
        index.load(saved, CODEX_NOW)
    assert "no Codex use of codex saved" in caplog.text
    index.refresh(CODEX_NOW)
    assert codex_views(index) == codex_views(test_codex.indexed(home))


def test_a_resumed_count_drops_files_it_cannot_reach_as_a_fresh_count_skips_them(tmp_path: Path) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    home, codex_saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    test_codex.indexed(home).save(codex_saved)
    locked = [projects / "-home-sam-dev-app" / SESSION, next(home.glob("sessions/*/*/*"))]
    for folder in locked:
        folder.chmod(0)
    try:
        index = resumed(projects, saved)
        fresh = spend.SpendIndex(projects)
        fresh.refresh(NOW)
        assert index._files == fresh._files
        assert len(index._files) == 2
        assert claude_views(index) == claude_views(fresh)
        codex_index = codex.CodexIndex((home,))
        codex_index.load(codex_saved, CODEX_NOW)
        assert codex_index.accounts[0]._files == {}
    finally:
        for folder in locked:
            folder.chmod(0o755)


def test_codex_counting_goes_on_from_scratch_when_its_save_does_not_resume(tmp_path: Path, monkeypatch, caplog) -> None:
    index = codex.CodexIndex((codex_home(tmp_path),))

    def broken(path, now):
        raise RuntimeError("cannot resume")

    class Stop(BaseException):
        pass

    def stop(seconds):
        raise Stop

    monkeypatch.setattr(index, "load", broken)
    monkeypatch.setattr(spend.time, "sleep", stop)
    with caplog.at_level(logging.INFO), pytest.raises(Stop):
        spend.refresh_codex_forever(index, tmp_path / "codex-use.pickle")
    assert "failed; counting it all again" in caplog.text
    assert len(index.accounts[0]._files) == 2


@pytest.mark.parametrize(("slow_seconds", "logged"), [(0, True), (60, False)])
def test_a_codex_count_is_logged_only_when_it_is_slow(tmp_path: Path, monkeypatch, caplog, slow_seconds, logged) -> None:
    index = codex.CodexIndex((codex_home(tmp_path),))

    class Stop(BaseException):
        pass

    def stop(seconds):
        raise Stop

    monkeypatch.setattr(spend, "SLOW_COUNT_SECONDS", slow_seconds)
    monkeypatch.setattr(spend.time, "sleep", stop)
    with caplog.at_level(logging.INFO), pytest.raises(Stop):
        spend.refresh_codex_forever(index, tmp_path / "codex-use.pickle")
    assert len(index.accounts[0]._files) == 2
    assert ("Codex use counted in" in caplog.text) is logged


def test_a_resumed_codex_folder_without_an_account_keeps_a_meter_read_before_the_end_of_its_newest_file(tmp_path: Path) -> None:
    home, saved = tmp_path / "codex", tmp_path / "codex-use.pickle"
    path = rollout(home, CODEX_SESSION, [meta(5, "exec"), count(5, 100, 0, 10, used=42.0)])
    # A long line after the reading, so _latest_week, reading only the end of the file, finds no meter.
    with path.open("a") as handle:
        handle.write(json.dumps({"timestamp": test_codex.at(4), "type": "response_item",
                                 "payload": {"text": "x" * (2 * codex.LATEST_TAIL_BYTES)}}) + "\n")
    fresh = test_codex.indexed(home)
    assert fresh.weeks(CODEX_NOW)[0]["week"]["used"] == 42.0
    fresh.save(saved)
    index = codex.CodexIndex((home,))
    assert index.weeks(CODEX_NOW) == []
    index.load(saved, CODEX_NOW)
    index.refresh(CODEX_NOW)
    assert index.weeks(CODEX_NOW) == fresh.weeks(CODEX_NOW)


def test_a_folder_signed_out_since_the_save_does_not_take_its_former_accounts_meter(tmp_path: Path) -> None:
    home, saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    test_codex.signed_in(home, "sam@example.com")
    # The account's own meter, newer than any reading in the files, as the account endpoint gave it.
    (home / "cockpit-usage.json").write_text(json.dumps({"sam@example.com": {
        "used": 77.0, "resets_at": "2026-01-17T10:00:00Z", "plan": "pro", "captured_at": test_codex.at(0)}}))
    signed = test_codex.indexed(home)
    assert signed.accounts[0]._week["used"] == 77.0
    signed.save(saved)
    (home / "auth.json").unlink()
    index = codex.CodexIndex((home,))
    index.load(saved, CODEX_NOW)
    index.refresh(CODEX_NOW)
    fresh = test_codex.indexed(home)
    assert index.accounts[0]._week == fresh.accounts[0]._week
    assert fresh.accounts[0]._week["used"] == 12.0


def _cut_to_first_line(path: Path) -> None:
    """As a restore from a copy taken before Cockpit's last save leaves it."""
    path.write_bytes(path.read_bytes().split(b"\n", 1)[0] + b"\n")


def test_a_transcript_replaced_by_a_shorter_copy_while_cockpit_was_down_is_a_warning_and_read_on(
    tmp_path: Path, caplog
) -> None:
    projects, saved = claude_projects(tmp_path), tmp_path / "claude-use.pickle"
    before = spend.SpendIndex(projects)
    before.refresh(NOW)
    before.save(saved)
    path = projects / "-home-sam-dev-app" / f"{SESSION}.jsonl"
    _cut_to_first_line(path)
    index = spend.SpendIndex(projects)
    with caplog.at_level(logging.WARNING):
        index.load(saved, NOW)
        index.refresh(NOW)
    assert [record.levelname for record in caplog.records if "shrank" in record.message] == ["WARNING"]
    assert "while Cockpit was down" in caplog.text
    assert index._files[path].offset == path.stat().st_size
    transcript(projects, SESSION, [prompt(5, "Next"), call("next", 6, usage(read=1500, output=100))])
    index.refresh(NOW)
    assert "next" in index._seen


def test_a_codex_file_replaced_by_a_shorter_copy_while_cockpit_was_down_is_a_warning(tmp_path: Path, caplog) -> None:
    home, saved = codex_home(tmp_path), tmp_path / "codex-use.pickle"
    test_codex.indexed(home).save(saved)
    child = next(path for path in home.glob("sessions/**/*.jsonl") if CHILD in path.name)
    _cut_to_first_line(child)
    index = codex.CodexIndex((home,))
    with caplog.at_level(logging.WARNING):
        index.load(saved, CODEX_NOW)
        index.refresh(CODEX_NOW)
    assert [record.levelname for record in caplog.records if "shrank" in record.message] == ["WARNING"]
    assert index.accounts[0]._files[child].offset == child.stat().st_size
