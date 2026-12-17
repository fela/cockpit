from __future__ import annotations

import contextlib
import shutil
import sqlite3
import subprocess
import tempfile
import time
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

from cockpit import config, db, offload


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path]:
    """A main checkout with one worktree, as Cockpit's own checkouts are laid out."""
    main = tmp_path / "repo"
    (main / "tests").mkdir(parents=True)
    (main / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run([*git, "-C", str(main), "add", "."], check=True)
    subprocess.run([*git, "-C", str(main), "commit", "-qm", "x"], check=True)
    worktree = main / ".claude" / "worktrees" / "wt"
    subprocess.run([*git, "-C", str(main), "worktree", "add", "-q", "-b", "wt", str(worktree)], check=True)
    return main, worktree


@pytest.fixture(autouse=True)
def _sockets_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the folder of the tool's connection out of the real home folder."""
    monkeypatch.setattr(offload, "SOCKET_DIR", tmp_path / "sockets")


def _plan(command: str, cwd: Path, main: Path, env: dict[str, str] | None = None) -> offload.Plan | None:
    return offload.plan(command, cwd, env or {"PATH": "/usr/bin"}, config.Offload(host="box", repos=(main,)))


def test_a_test_run_in_a_main_checkout_goes_to_the_host(checkouts: tuple[Path, Path]) -> None:
    main, _ = checkouts
    work = _plan("uv run pytest tests/test_x.py -q 2>&1 | tail -20", main, main)
    assert work == offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))


def test_a_test_run_in_a_worktree_copies_its_main_checkout_too(checkouts: tuple[Path, Path]) -> None:
    main, worktree = checkouts
    work = _plan("timeout 600 .venv/bin/python -m pytest -x", worktree, main)
    assert work is not None
    assert (work.roots, work.ran_in, work.mains) == ((main, worktree), (worktree,), (main,))


def test_a_cd_into_a_worktree_follows_it(checkouts: tuple[Path, Path]) -> None:
    main, worktree = checkouts
    for command in (f"cd {worktree} && pytest", f"cd {worktree}\npytest -q", "cd .claude/worktrees/wt; pytest"):
        work = _plan(command, main, main)
        assert work is not None, command
        assert work.ran_in == (main, worktree), command


def test_output_under_tmp_and_the_job_folder_comes_back(checkouts: tuple[Path, Path]) -> None:
    main, _ = checkouts
    job = config.HOME / ".claude" / "jobs" / "j"
    env = {"PATH": "/usr/bin", "CLAUDE_JOB_DIR": str(job)}
    work = _plan("pytest --basetemp=/tmp/run-1 > $CLAUDE_JOB_DIR/tmp/out.txt 2>/dev/null", main, main, env)
    assert work is not None
    assert work.extras == (job / "tmp" / "out.txt", Path("/tmp/run-1"))


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "pytest -q # local",
        "pytest $(git diff --name-only)",
        "pytest `ls`",
        "(pytest)",
        "pytest <<EOF\nx\nEOF",
        "pytest; rm -rf build",
        "git commit -qam wip && pytest",
        "pytest && cockpit step done 1",
        "cd frontend && bun install",
        "npm ci",
        "npm exec vitest",
        "npm --prefix other test",
        "npm",
        'node -e \'require("fs").rmSync("build", {recursive: true})\'',
        "node --env-file=.env scripts/session.ts",
        "node",
        "node inspect scripts/build.ts",
        'bun -e \'require("fs").writeFileSync("/tmp/x", "")\'',
        "bun",
        "python .claude/worktrees/wt/tests/test_x.py",
        "pytest .claude/worktrees/wt/tests",
        "pytest -k $PATTERN",
        "pytest > ~/out.txt",
        "pytest --basetemp=/tmp",
        "cd /tmp && pytest",
        "cd .. && pytest",
        "uv run --directory other pytest",
        "pytest 'unclosed",
        "echo pytest",
        "pytest # tests\nrm -f notes.txt",
        "pytest > /tmp/results.log 2>&1 &",
        "env '-Srm -rf build' pytest",
        "env -C /tmp pytest",
        "pytest --junitxml=/var/tmp/results.xml",
        "pytest --junitxml=/dev/shm/results.xml",
        'python -c \'-__import__("os").system("rm -rf build")\' -m pytest',
    ],
)
def test_other_commands_run_here(checkouts: tuple[Path, Path], command: str) -> None:
    main, _ = checkouts
    assert _plan(command, main, main) is None


def test_python_options_before_m_are_read_past(checkouts: tuple[Path, Path]) -> None:
    main, _ = checkouts
    assert _plan("python3 -X dev -W error -B -m pytest -q", main, main) is not None


@pytest.mark.parametrize(
    "command",
    [
        "bun test frontend",
        "uv run python scripts/render_app_icons.py | tail -5",
        "npm test 2>&1 | tail -20",
        "cd tests && npm run build",
        "node scripts/build.ts && npm test",
    ],
)
def test_bun_npm_node_and_python_scripts_go_too(checkouts: tuple[Path, Path], command: str) -> None:
    main, _ = checkouts
    assert _plan(command, main, main) is not None


@pytest.mark.parametrize(
    "command",
    [
        "set -o pipefail; pytest -q 2>&1 | tail -15",
        "set -e; pytest -q",
        "set -euo pipefail; pytest -q | tail -5",
        "set -eo pipefail -x && pytest -q",
        "set -e -o errexit -o nounset; npm test",
        "set -eu -o pipefail\npytest -q",
        "set -o pipefail;\npytest -q",
        "  set -e&&pytest -q",
    ],
)
def test_a_command_that_first_switches_shell_options_on_goes_too(checkouts: tuple[Path, Path], command: str) -> None:
    main, _ = checkouts
    assert _plan(command, main, main) is not None


@pytest.mark.parametrize(
    "command",
    [
        "set; pytest",
        "set -; pytest",
        "set -o; pytest",
        "set -o posix; pytest",
        "set -o pipefail build; pytest",
        "set -- a b; pytest",
        "set build; pytest",
        "set -a; pytest",
        "set +e; pytest",
        "set -eo pipefailx; pytest",
        "set -o pipefail",
        "set -o pipefail;",
        "./set -e; pytest",
        "env set -e && pytest",
        "python -m set -e; pytest",
        "set -e '>' /tmp/report.txt; pytest",
        "set -e ';' pytest",
        "set -o 'pipefail'; pytest",
        "set -e | pytest",
        "cd . && set -e && pytest",
        "set -e; set -x; pytest",
        " set -e && pytest",
    ],
)
def test_set_anywhere_else_or_with_anything_else_runs_here(checkouts: tuple[Path, Path], command: str) -> None:
    main, _ = checkouts
    assert _plan(command, main, main) is None


def test_output_through_a_symlink_runs_here(checkouts: tuple[Path, Path]) -> None:
    main, _ = checkouts
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        (Path(folder) / "link").symlink_to(main.parent)
        assert _plan(f"pytest --basetemp={folder}/link/run", main, main) is None


def test_a_checkout_the_setup_does_not_name_runs_here(checkouts: tuple[Path, Path], tmp_path: Path) -> None:
    main, _ = checkouts
    assert offload.plan("pytest", main, {}, config.Offload(host="box", repos=(tmp_path / "other",))) is None


def test_a_command_that_cannot_go_runs_here_and_says_why(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts
    ran: list[str] = []
    monkeypatch.setattr(offload, "_here", lambda command, cwd: ran.append(command) or 0)
    monkeypatch.setattr(offload, "_there", lambda *args: pytest.fail("nothing should go to the host"))
    for setup_offload, command, reason in (
        (None, "pytest", "names no offload host"),
        (config.Offload(host="box", repos=(main,)), "git status", "This runs here: it is not a test run"),
    ):
        monkeypatch.setattr(offload.config, "setup", lambda found=setup_offload: types.SimpleNamespace(offload=found))
        assert offload.run(command, main, {"PATH": "/usr/bin"}) == 0
        assert reason in capsys.readouterr().err
    assert ran == ["pytest", "git status"]


def test_a_lock_folder_that_cannot_be_written_runs_the_command_here_and_says_so(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # A sandbox that keeps the home folder read-only, such as a Codex thread's, refuses the lock file.
    main, _ = checkouts
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(offload, "CONTROL_DIR", blocker / "cockpit-offload")
    monkeypatch.setattr(offload.config, "setup", lambda: types.SimpleNamespace(offload=config.Offload("box", (main,))))
    monkeypatch.setattr(offload, "_connect", lambda host: pytest.fail("nothing should go to the host"))
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(offload, "_record", lambda place, message: recorded.append((place, message)))
    ran: list[str] = []
    monkeypatch.setattr(offload, "_here", lambda command, cwd: ran.append(command) or 7)
    assert offload.run("pytest -q", main, {"PATH": "/usr/bin"}) == 7
    assert ran == ["pytest -q"]
    [(place, message)] = recorded
    assert place == "copy" and message.startswith("Could not use box, so this runs here instead:")
    assert str(blocker) in message


def test_a_link_left_where_a_lock_file_goes_is_refused_and_its_target_is_kept(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A sandboxed Codex thread may write the lock folder (SPEC BG-29); a run outside the sandbox must not empty what
    # a link there points at.
    main, _ = checkouts
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "locks")
    offload._hold(main).close()
    [lock] = offload.CONTROL_DIR.iterdir()
    kept = tmp_path / "kept"
    kept.write_text("kept")
    lock.unlink()
    lock.symlink_to(kept)
    monkeypatch.setattr(offload.config, "setup", lambda: types.SimpleNamespace(offload=config.Offload("box", (main,))))
    monkeypatch.setattr(offload, "_connect", lambda host: pytest.fail("nothing should go to the host"))
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(offload, "_record", lambda place, message: recorded.append((place, message)))
    monkeypatch.setattr(offload, "_here", lambda command, cwd: 7)
    assert offload.run("pytest -q", main, {"PATH": "/usr/bin"}) == 7
    assert kept.read_text() == "kept"
    [(_, message)] = recorded
    assert message.startswith("Could not use box, so this runs here instead:") and str(lock) in message


def test_a_run_outside_a_sandbox_keeps_its_connection_in_a_folder_only_it_can_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "locks")
    assert f"ControlPath={tmp_path / 'sockets'}/%C" in offload._ssh_options()
    assert (tmp_path / "sockets").stat().st_mode & 0o777 == 0o700
    assert list((tmp_path / "sockets").iterdir()) == []


def test_the_shared_connection_names_no_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Cockpit stops what a finished session left running by the session id in its environment (leftovers.py).
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "locks")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-1111-4111-8111-111111111111")
    calls: list[dict] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 255 if "check" in args else 0)

    monkeypatch.setattr(offload.subprocess, "run", run)
    offload._connect("box")
    [_, opened] = calls
    assert "ControlMaster=yes" in opened["args"] and "CLAUDE_CODE_SESSION_ID" not in opened["env"]


@pytest.mark.parametrize("made_before", [True, False])
def test_a_run_refused_its_connection_folder_keeps_the_connection_in_the_lock_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, made_before: bool
) -> None:
    # A Codex thread's sandbox refuses writing in the home folder, but for the lock folder (SPEC BG-29).
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "locks")
    monkeypatch.setattr(offload, "SOCKET_DIR", home / "sockets")
    if made_before:
        (home / "sockets").mkdir(mode=0o500)
    else:
        home.chmod(0o500)
    try:
        assert f"ControlPath={tmp_path / 'locks'}/%C" in offload._ssh_options()
    finally:
        # pytest keeps its last runs' folders, and a folder no one can write stops `claude rm` from removing the
        # session that ran the tests.
        for folder in (home, home / "sockets"):
            if folder.exists():
                folder.chmod(0o700)


def test_a_connection_folder_that_fails_another_way_runs_the_command_here_and_says_so(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    main, _ = checkouts
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "locks")
    monkeypatch.setattr(offload, "SOCKET_DIR", blocker / "sockets")
    monkeypatch.setattr(offload.config, "setup", lambda: types.SimpleNamespace(offload=config.Offload("box", (main,))))
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(offload, "_record", lambda place, message: recorded.append((place, message)))
    monkeypatch.setattr(offload, "_here", lambda command, cwd: 7)
    assert offload.run("pytest -q", main, {"PATH": "/usr/bin"}) == 7
    [(place, message)] = recorded
    assert place == "copy" and message.startswith("Could not use box, so this runs here instead:")
    assert str(blocker) in message


def _script(command: str, cwd: Path) -> str:
    work = offload.Plan(host="box", roots=(cwd,), ran_in=(cwd,), extras=(), mains=(cwd,))
    return offload._remote_script(command, cwd, {"PATH": "/usr/bin:/bin"}, work, str(cwd / "marker" / "run-1"))


def test_the_host_script_removes_a_named_file_that_is_gone_here(tmp_path: Path) -> None:
    # One machine plays both: the earlier run's copy is made after the plan, as if it were still on the host.
    kept, gone = tmp_path / "out" / "kept.log", tmp_path / "out" / "gone.log"
    kept.parent.mkdir()
    kept.write_text("here\n")
    work = offload.Plan(host="box", roots=(tmp_path,), ran_in=(tmp_path,), extras=(kept, gone), mains=(tmp_path,))
    script = offload._remote_script(
        f"cat {gone} 2>/dev/null; cat {kept}", tmp_path, {}, work, str(tmp_path / "m" / "r")
    )
    gone.write_text("an earlier run's\n")
    with subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as running:
        assert running.stdout is not None
        output = running.stdout.read()
        code = running.wait(timeout=10)
    assert (code, output, gone.exists()) == (0, "here\n", False)


def test_a_failed_offload_joins_the_sweeps_errors(migrated_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shutil.copyfile(migrated_db, config.DB_PATH)
    offload._record("push", "rsync to box failed")
    assert "Could not record" not in capsys.readouterr().err
    conn = db.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT page, place, message FROM page_errors").fetchall()
    conn.close()
    assert [tuple(row) for row in rows] == [("offload", "push", "rsync to box failed")]


def test_the_host_script_passes_the_exit_code_and_output(tmp_path: Path) -> None:
    # stdin stays open, as ssh's does while the session waits for the command.
    script = _script("pwd; exit 3", tmp_path)
    with subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as running:
        assert running.stdout is not None
        output = running.stdout.read()
        code = running.wait(timeout=10)
    assert (code, output) == (3, f"{tmp_path}\n")


def test_the_host_script_stops_the_command_when_its_connection_ends(tmp_path: Path) -> None:
    marker = tmp_path / "finished"
    script = _script(f"sleep 20; touch {marker}", tmp_path)
    with subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE) as running:
        time.sleep(0.5)
        started = time.monotonic()
        assert running.stdin is not None
        running.stdin.close()
        running.wait(timeout=10)
    assert time.monotonic() - started < 8
    assert not marker.exists()
    assert subprocess.run(["pgrep", "-f", f"touch {marker}"], capture_output=True, check=False).returncode == 1


def test_the_host_script_stops_a_command_whose_connection_ends_at_once(tmp_path: Path) -> None:
    # The connection can end before setsid has given the command its own process group.
    marker = tmp_path / "finished"
    script = _script(f"sleep 20; touch {marker}", tmp_path)
    started = time.monotonic()
    subprocess.run(["bash", "-c", script], stdin=subprocess.DEVNULL, timeout=10, check=False)
    assert time.monotonic() - started < 4
    assert not marker.exists()


def test_the_host_script_ends_what_the_command_left_running(tmp_path: Path) -> None:
    marker = tmp_path / "finished"
    # The child ignores TERM, so only the KILL after the command ends stops it.
    script = _script(f"(trap '' TERM; sleep 20; touch {marker}) & wait", tmp_path)
    with subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE) as running:
        time.sleep(0.5)
        assert running.stdin is not None
        running.stdin.close()
        running.wait(timeout=10)
    time.sleep(0.5)
    assert subprocess.run(["pgrep", "-f", f"touch {marker}"], capture_output=True, check=False).returncode == 1
    assert (tmp_path / "marker" / "run-1").exists()


def test_a_venv_linked_outside_the_copy_runs_here_and_says_so(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, worktree = checkouts
    other = main / ".claude" / "worktrees" / "other"
    (other / ".venv").mkdir(parents=True)
    (main / ".venv").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(offload, "_here", lambda command, cwd: sent.append(f"here {cwd.name}") or 0)
    monkeypatch.setattr(offload, "_there", lambda command, cwd, env, work: sent.append(f"there {cwd.name}") or 0)
    monkeypatch.setattr(offload.config, "setup", lambda: types.SimpleNamespace(offload=config.Offload("box", (main,))))
    # The main checkout's .venv is copied with it; another worktree's is not.
    (worktree / ".venv").symlink_to(main / ".venv")
    assert offload.run(".venv/bin/python -m pytest", worktree, {"PATH": "/usr/bin"}) == 0
    (worktree / ".venv").unlink()
    (worktree / ".venv").symlink_to(other / ".venv")
    assert offload.run(".venv/bin/python -m pytest", worktree, {"PATH": "/usr/bin"}) == 0
    assert sent == ["there wt", "here wt"]
    assert f"{worktree / '.venv'} links to {other / '.venv'}" in capsys.readouterr().err


def _fake_rsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codes: list[int], error: str) -> Path:
    """Put an rsync on PATH that exits with each of `codes` in turn and logs one line per run."""
    bin_dir, runs = tmp_path / "bin", tmp_path / "runs"
    bin_dir.mkdir()
    cases = " ".join(f"{index}) exit {code};;" for index, code in enumerate(codes))
    (bin_dir / "rsync").write_text(
        f"#!/bin/sh\necho run >> {runs}\necho '{error}' >&2\ncase $(($(wc -l < {runs}) - 1)) in {cases} esac\n"
    )
    (bin_dir / "rsync").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return runs


def test_a_copy_leaves_out_git_ignored_files_but_the_installed_packages(
    checkouts: tuple[Path, Path], tmp_path: Path
) -> None:
    main, _ = checkouts
    (main / ".gitignore").write_text(".env\nsecrets/\nnode_modules/\n.venv\n*.json\ndist/\n")
    ignored = (".env", "secrets/key", "a*b.json", "c\\d.json", "e\\f*.json", "dist/x.js")
    for name in (*ignored, "node_modules/pkg/index.js", ".venv/bin/python"):
        (main / name).parent.mkdir(parents=True, exist_ok=True)
        (main / name).write_text(name)
    for name in ("a1b.txt", "cd.txt", "ef1.txt"):
        (main / name).write_text("not ignored")
    there = tmp_path / "there"
    (there / "secrets").mkdir(parents=True)
    (there / "secrets" / "old-key").write_text("copied before")
    with tempfile.NamedTemporaryFile("wb") as rules:
        rules.write(offload._hidden(offload._left_here(main)))
        rules.flush()
        subprocess.run(
            ["rsync", "-a", "--delete", offload.WORKTREES, "--from0", f"--filter=merge {rules.name}", f"{main}/",
             f"{there}/"],
            check=True,
        )  # fmt: skip
    copied = {str(path.relative_to(there)) for path in there.rglob("*") if path.is_file() and ".git" not in path.parts}
    kept = {".gitignore", "tests/test_x.py", "a1b.txt", "cd.txt", "ef1.txt"}
    assert copied == kept | {"node_modules/pkg/index.js", ".venv/bin/python"}


def test_a_copy_removes_a_venv_made_there_and_keeps_the_caches_of_folders_that_stay(
    checkouts: tuple[Path, Path], tmp_path: Path
) -> None:
    main, _ = checkouts
    (main / "tests" / "__pycache__").mkdir()
    (main / "tests" / "__pycache__" / "here.pyc").write_text("made here")
    there = tmp_path / "there"
    made_there = (".venv/bin/python", ".venv/lib/pkg/__pycache__/pkg.pyc", "tests/__pycache__/there.pyc")
    for name in made_there:
        (there / name).parent.mkdir(parents=True, exist_ok=True)
        (there / name).write_text(name)
    subprocess.run(["rsync", "-a", "--delete", *offload.CACHES, f"{main}/", f"{there}/"], check=True)
    assert not (there / ".venv").exists()
    assert {path.name for path in (there / "tests" / "__pycache__").iterdir()} == {"there.pyc"}


def test_a_copy_fails_when_git_cannot_list_the_ignored_files(tmp_path: Path) -> None:
    with pytest.raises(offload.OffloadError, match="listing the git-ignored files"):
        offload._left_here(tmp_path)


def test_a_copy_there_that_saw_files_vanish_runs_again(
    checkouts: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts
    vanished = 'file has vanished: "/repo/.git/objects/maintenance.lock"'
    runs = _fake_rsync(tmp_path, monkeypatch, [24, 0], vanished)
    offload._push(offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,)))
    assert len(runs.read_text().splitlines()) == 2
    assert f"Copying again, as files vanished during the copy: {vanished}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("codes", "retry_vanished", "runs_made"),
    [([24, 24, 24, 0], True, 3), ([23, 0], True, 1), ([24, 0], False, 1)],
)
def test_rsync_fails_on_other_errors_on_vanishing_on_the_way_back_and_when_files_keep_vanishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codes: list[int], retry_vanished: bool, runs_made: int
) -> None:
    runs = _fake_rsync(tmp_path, monkeypatch, codes, "rsync error")
    with pytest.raises(offload.OffloadError, match=f"failed \\({codes[runs_made - 1]}\\): rsync error"):
        offload._rsync("a/", "box:a/", retry_vanished=retry_vanished)
    assert len(runs.read_text().splitlines()) == runs_made


DENIED = (
    'rsync: [sender] send_files failed to open "PYT/test_a0/emergency/1.jsonl": Permission denied (13)\n'
    'rsync: [sender] opendir "PYT/test_b0/proc/10/fd" failed: Permission denied (13)\n'
)
PARTIAL = "rsync error: some files/attrs were not transferred (see previous errors) (code 23) at main.c(1927)"


def test_copy_back_leaves_there_the_files_a_command_made_unreadable_in_a_folder_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pyt = tmp_path / "pyt"
    _fake_rsync(tmp_path, monkeypatch, [23], (DENIED + PARTIAL).replace("PYT", str(pyt)))
    work = offload.Plan(host="box", roots=(), ran_in=(), extras=(pyt,), mains=())
    assert offload._pull_changed(work, "marker", time.time_ns()) is False
    assert (
        f"left unreadable there stay there: {pyt}/test_a0/emergency/1.jsonl, {pyt}/test_b0/proc/10/fd"
        in capsys.readouterr().err
    )


def test_copy_back_reads_the_bytes_rsync_escapes_in_the_paths_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pyt = tmp_path / "café"
    escaped = str(pyt).replace("é", "\\#303\\#251")
    _fake_rsync(tmp_path, monkeypatch, [23], (DENIED + PARTIAL).replace("PYT", escaped))
    work = offload.Plan(host="box", roots=(), ran_in=(), extras=(pyt,), mains=())
    assert offload._pull_changed(work, "marker", time.time_ns()) is False
    assert f"left unreadable there stay there: {escaped}/test_a0/emergency/1.jsonl" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("code", "error"),
    [
        (23, DENIED + 'rsync: [receiver] write failed on "PYT/x": No space left on device (28)\n' + PARTIAL),
        (23, 'rsync: [sender] send_files failed to open "PYT": Permission denied (13)\n' + PARTIAL),
        (23, 'rsync: [sender] send_files failed to open "PYT-old/a": Permission denied (13)\n' + PARTIAL),
        (23, PARTIAL),
        (12, DENIED + PARTIAL),
    ],
)
def test_copy_back_of_a_folder_the_command_names_fails_on_any_other_rsync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, error: str
) -> None:
    _fake_rsync(tmp_path, monkeypatch, [code], error.replace("PYT", str(tmp_path / "pyt")))
    work = offload.Plan(host="box", roots=(), ran_in=(), extras=(tmp_path / "pyt",), mains=())
    with pytest.raises(offload.RsyncError, match=f"failed \\({code}\\)"):
        offload._pull_changed(work, "marker", time.time_ns())


def test_a_command_naming_another_checkout_runs_here_and_a_plain_folder_goes(checkouts: tuple[Path, Path]) -> None:
    main, _ = checkouts
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        subprocess.run(["git", "init", "-q", f"{folder}/clone"], check=True)
        (Path(folder) / "plain").mkdir()
        # Its copy would take that checkout's git-ignored files along.
        assert _plan(f"npm run build --prefix {folder}/clone", main, main) is None
        assert _plan(f"pytest {folder}/clone/tests", main, main) is None
        work = _plan(f"pytest --basetemp={folder}/plain/run", main, main)
        assert work is not None
        assert work.extras == (Path(folder) / "plain" / "run",)


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "protocol.file.allow=always"]


def test_a_command_naming_a_submodule_or_a_checkout_with_its_own_git_folder_runs_here(
    checkouts: tuple[Path, Path],
) -> None:
    main, _ = checkouts
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        subprocess.run([*GIT, "init", "-q", f"{folder}/top"], check=True)
        subprocess.run([*GIT, "-C", f"{folder}/top", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run([*GIT, "-C", f"{folder}/top", "submodule", "add", "-q", str(main), "sub"], check=True)
        subprocess.run(
            [*GIT, "init", "-q", "--separate-git-dir", f"{folder}/elsewhere.git", f"{folder}/apart"], check=True
        )
        # The copy would take all of node_modules, with the repository inside it.
        subprocess.run([*GIT, "init", "-q", f"{folder}/deps/node_modules/lib"], check=True)
        # A link in a repository's node_modules leading outside it still leaves node_modules inside the repository.
        Path(f"{folder}/outside").mkdir()
        Path(f"{folder}/top/node_modules").mkdir()
        Path(f"{folder}/top/node_modules/pkg").symlink_to(f"{folder}/outside")
        Path(f"{folder}/deps/node_modules/lib/pkg").symlink_to(f"{folder}/outside")
        for named in (
            "top/sub/run",
            "top/.git/run",
            "apart/run",
            "elsewhere.git/run",
            "deps/node_modules/lib/run",
            "top/node_modules/pkg/run",
            "deps/node_modules/lib/pkg/run",
        ):
            assert _plan(f"pytest --basetemp={folder}/{named}", main, main) is None, named
        # A name too long for the file system is a folder the command makes, not an error here.
        assert _plan(f"pytest --basetemp={folder}/outside/{'x' * 300}/run", main, main) is not None


def test_a_checkout_holding_a_submodule_or_another_repository_runs_here(checkouts: tuple[Path, Path]) -> None:
    main, worktree = checkouts
    # The main checkout's worktrees are repositories in it too, but its copy leaves them out.
    assert _plan("pytest", main, main) is not None
    assert _plan("pytest", worktree, main) is not None
    head = subprocess.run(["git", "-C", str(main), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    # A submodule entry without .gitmodules, as when that file was deleted or is not yet written.
    subprocess.run(
        ["git", "-C", str(main), "update-index", "--add", "--cacheinfo", f"160000,{head.stdout.strip()},lib"],
        check=True,
    )
    assert _plan("pytest", main, main) is None
    subprocess.run(["git", "-C", str(main), "rm", "-q", "--cached", "lib"], check=True)
    subprocess.run(["git", "init", "-q", str(worktree / "vendor" / "lib")], check=True)
    assert _plan("pytest", worktree, main) is None


def test_copy_back_keeps_the_git_ignored_files_here_and_brings_the_rest(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts
    (main / ".gitignore").write_text(".env\ndist/\n")
    (main / ".env").write_text("this machine's secret")
    copied: list[bytes] = []

    def rsync(*args: str, retry_vanished: bool) -> None:
        listing = next(arg for arg in args if arg.startswith("--files-from="))
        copied.extend(Path(listing.removeprefix("--files-from=")).read_bytes().split(b"\0"))

    monkeypatch.setattr(offload, "_changed_there", lambda work, root, marker: [".env", "dist/x.js", "tests/test_x.py"])
    monkeypatch.setattr(offload, "_rsync", rsync)
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._pull_changed(work, "marker", time.time_ns()) is True
    assert copied == [b"dist/x.js", b"tests/test_x.py"]
    assert "git-ignored files the command wrote there exist here already, so this machine's versions stay: .env." in (
        capsys.readouterr().err
    )


def test_copy_back_leaves_there_a_file_in_a_folder_that_is_a_file_or_a_link_here(
    checkouts: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts
    (main / ".gitignore").write_text(".env\n")
    (main / ".env").write_text("this machine's secret")
    (main / "linked").symlink_to(tmp_path)
    copied: list[bytes] = []

    def rsync(*args: str, retry_vanished: bool) -> None:
        listing = next(arg for arg in args if arg.startswith("--files-from="))
        copied.extend(Path(listing.removeprefix("--files-from=")).read_bytes().split(b"\0"))

    changed = [".env/generated", "linked/out.txt", "tests/test_x.py"]
    monkeypatch.setattr(offload, "_changed_there", lambda work, root, marker: changed)
    monkeypatch.setattr(offload, "_rsync", rsync)
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._pull_changed(work, "marker", time.time_ns()) is False
    assert copied == [b"tests/test_x.py"]
    assert "a folder that is a file or a link here, so they stay there: .env/generated, linked/out.txt" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize("failure", ["timeout", "exit"])
def test_copy_back_that_brought_every_file_keeps_its_result_when_the_marker_cannot_be_removed(
    failure: str, checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts

    def ssh(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired("ssh", 60)
        return subprocess.CompletedProcess(args, 255, b"", b"ssh: connect to host box port 22: Connection refused\n")

    monkeypatch.setattr(offload, "_pull_changed", lambda work, marker, copied_at: True)
    monkeypatch.setattr(offload.subprocess, "run", ssh)
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._pull(work, "/locks/run-1", time.time_ns()) is True
    said = capsys.readouterr().err
    assert "The empty file /locks/run-1 stays on box: removing it failed" in said
    if failure == "exit":
        assert "(exit 255: ssh: connect to host box port 22: Connection refused)" in said


def test_copy_back_says_nothing_when_the_marker_is_removed(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main, _ = checkouts
    monkeypatch.setattr(offload, "_pull_changed", lambda work, marker, copied_at: False)
    monkeypatch.setattr(offload.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, b"", b""))
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._pull(work, "/locks/run-1", time.time_ns()) is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("code_there", "kept_ignored", "code"), [(0, True, 1), (0, False, 0), (3, True, 3)])
def test_a_command_that_passed_there_ends_with_an_error_when_its_git_ignored_output_stayed_old_here(
    code_there: int,
    kept_ignored: bool,
    code: int,
    checkouts: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main, _ = checkouts

    @contextlib.contextmanager
    def ssh(*args: object, **kwargs: object) -> Iterator[types.SimpleNamespace]:
        yield types.SimpleNamespace(wait=lambda: code_there)

    monkeypatch.setattr(offload, "_hold", lambda root: (tmp_path / "lock").open("w"))
    monkeypatch.setattr(offload, "_connect", lambda host: None)
    monkeypatch.setattr(offload, "_push", lambda work: None)
    monkeypatch.setattr(offload.subprocess, "Popen", ssh)
    monkeypatch.setattr(offload, "_pull", lambda work, marker, copied_at: kept_ignored)
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._there("python demo/build.py", main, {"PATH": "/usr/bin"}, work) == code
    said = "still this machine's versions, not the ones the command wrote" in capsys.readouterr().err
    assert said == (code_there == 0 and kept_ignored)


@pytest.mark.parametrize(("code_there", "code"), [(0, 1), (3, 3)])
def test_a_command_whose_files_did_not_come_back_never_ends_with_exit_code_0(
    code_there: int,
    code: int,
    checkouts: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, _ = checkouts
    recorded = []

    @contextlib.contextmanager
    def ssh(*args: object, **kwargs: object) -> Iterator[types.SimpleNamespace]:
        yield types.SimpleNamespace(wait=lambda: code_there)

    def pull(work: offload.Plan, marker: str, copied_at: int) -> bool:
        raise offload.OffloadError("rsync ended with 12")

    monkeypatch.setattr(offload, "_hold", lambda root: (tmp_path / "lock").open("w"))
    monkeypatch.setattr(offload, "_connect", lambda host: None)
    monkeypatch.setattr(offload, "_push", lambda work: None)
    monkeypatch.setattr(offload.subprocess, "Popen", ssh)
    monkeypatch.setattr(offload, "_pull", pull)
    monkeypatch.setattr(offload, "_record", lambda place, message: recorded.append(place))
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    assert offload._there("python demo/build.py", main, {"PATH": "/usr/bin"}, work) == code
    assert recorded == ["copy back"]


def test_a_copy_leaves_out_git_ignored_files_made_while_it_ran(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = checkouts
    rules: list[bytes] = []

    def rsync(*args: str, retry_vanished: bool) -> None:
        merge = next(arg for arg in args if arg.startswith("--filter=merge "))
        rules.append(Path(merge.removeprefix("--filter=merge ")).read_bytes())

    monkeypatch.setattr(offload, "_rsync", rsync)
    work = offload.Plan(host="box", roots=(main,), ran_in=(main,), extras=(), mains=(main,))
    listings = iter([[".env"], [".env", "late.log"], [".env", "late.log"]])
    monkeypatch.setattr(offload, "_left_here", lambda root: next(listings))
    offload._push(work)
    assert rules == [b"-s /.env\0", b"-s /.env\0-s /late.log\0"]
    # A checkout that keeps making git-ignored files during every copy runs here.
    rules.clear()
    listings = iter([[], ["a.log"], ["a.log", "b.log"], ["a.log", "b.log", "c.log"]])
    with pytest.raises(offload.OffloadError, match=r"kept appearing in .*: c\.log"):
        offload._push(work)
    assert len(rules) == offload.VANISHED_TRIES


def test_a_git_ignored_path_too_long_for_rsync_fails_the_copy() -> None:
    assert offload._hidden(["a" * (offload.RULE_LIMIT - 2)]) == b"-s /" + b"a" * (offload.RULE_LIMIT - 2) + b"\0"
    with pytest.raises(offload.OffloadError, match="too long for rsync"):
        offload._hidden(["a" * (offload.RULE_LIMIT - 1)])
    # Escaping a wildcard doubles its length.
    with pytest.raises(offload.OffloadError, match="too long for rsync"):
        offload._hidden(["*" * (offload.RULE_LIMIT // 2)])
