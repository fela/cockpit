"""Records the test map that tests/affected.py picks from: `.venv/bin/python -m tests.record --commit BRANCH --workers 4`.

It checks the commit out into a folder of its own, installs there what the commit's uv.lock names, and runs each test
file in a pytest process of its own with the recorder in tests/tracer loaded, so what one test file uses is never
mixed with another's. For each test file that passes it writes what the file ran, read and listed.

With a map already there it runs only the test files that the changes since the map's commit can affect, the pick
`pytest --affected` makes, and keeps the rest of the map. `--all` records every test file again, which is also a
full run of the suite.

A test file that fails runs once more. It exits non-zero when a test file fails both times. Such a test file gets no
entry in the map: every `--affected` run includes it, and the next recording runs it again.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from tests import affected

# A test file that runs longer than this is stuck: the slowest takes under two minutes alone.
FILE_SECONDS = 1800


@dataclass(frozen=True)
class Run:
    """One test file's recording. `flaky` means it failed once and passed when run again; `events` are the
    recorder's lines from the run that counts."""

    test: str
    passed: bool
    flaky: bool
    seconds: float
    output: str
    events: frozenset[tuple[str, str, str]]


def _attempt(checkout: Path, test: str, out: Path) -> tuple[bool, float, str, frozenset[tuple[str, str, str]]]:
    out.mkdir()
    # The settings of whoever starts the recording stay out of it. Under a PYTHONPATH that names another checkout, the
    # Python processes that tests start import that checkout's code, and the map misses what they run in this one.
    # Under `--collect-only` in PYTEST_ADDOPTS, every test file passes without running a test.
    env = {
        **os.environ,
        "PYTHONPATH": str(checkout / "tests" / "tracer"),
        "COCKPIT_TEST_MAP_OUT": str(out),
        "COCKPIT_TEST_MAP_ROOT": str(checkout),
    }
    env.pop("PYTEST_ADDOPTS", None)
    started = time.monotonic()
    try:
        done = subprocess.run(
            [checkout / ".venv" / "bin" / "python", "-m", "pytest", test, "-n", "0", "-q"], check=False, cwd=checkout,
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=FILE_SECONDS,
        )
        passed, output = done.returncode == 0, done.stdout
    except subprocess.TimeoutExpired as stuck:
        passed, output = False, f"{stuck.stdout or ''}\nstopped after {FILE_SECONDS} seconds"
    events = set()
    for path in out.iterdir():
        for line in path.read_bytes().decode("utf-8", "surrogateescape").split("\n"):
            if line:
                kind, first, second = line.split("\t")
                events.add((kind, first, second))
    if passed and ("run", test, affected.MODULE) not in events:
        raise RuntimeError(f"{test} passed without the recorder seeing it load; is tests/tracer in the recorded commit?")
    return passed, time.monotonic() - started, output, frozenset(events)


def run_file(checkout: Path, test: str, out: Path) -> Run:
    """Record one test file of `checkout`, keeping the recorder's files under `out`. A failing file runs once more,
    because a recording shares the machine with other work and a test that depends on timing can lose."""
    out.mkdir()
    passed, seconds, output, events = _attempt(checkout, test, out / "first")
    if passed:
        return Run(test, True, False, seconds, output, events)
    passed, seconds, again, events = _attempt(checkout, test, out / "second")
    return Run(test, passed, passed, seconds, output if passed else again, events)


def record(checkout: Path, tests: list[str], workers: int) -> list[Run]:
    """Record each of `tests` in `checkout`, `workers` at a time."""
    with tempfile.TemporaryDirectory(prefix="cockpit-test-map-out-") as out, ThreadPoolExecutor(workers) as pool:
        return list(pool.map(lambda numbered: run_file(checkout, numbered[1], Path(out) / str(numbered[0])), enumerate(tests)))


def entry(run: Run, tracked: set[str], folders: set[str], names: Callable[[str], set[str]]) -> dict:
    """The map's entry for one run: only what the selection can compare, so files of the repository and, for
    Python files, the functions that tests/affected.py names the same way."""
    ran: dict[str, set[str]] = {}
    read, listed = set(), set()
    for kind, first, second in run.events:
        if kind == "run" and first in tracked and first.endswith(".py"):
            if second in names(first):
                ran.setdefault(first, set()).add(second)
        elif kind in ("run", "read", "program") and first in tracked:
            read.add(first)
        elif kind == "list" and first in folders:
            listed.add(first)
    return {
        "run": {path: sorted(found) for path, found in sorted(ran.items())},
        "read": sorted(read),
        "listed": sorted(listed),
        "seconds": round(run.seconds, 1),
    }


@contextlib.contextmanager
def checked_out(repository: Path, commit: str) -> Iterator[Path]:
    """`commit` in a worktree of its own, with what its uv.lock names installed in its .venv; removed afterwards.

    An environment of its own keeps the Python processes that tests start on this commit's code: one shared with
    another checkout imports that checkout's Cockpit instead."""
    folder = Path(tempfile.mkdtemp(prefix="cockpit-test-map-")).resolve()
    tree = folder / "checkout"
    try:
        affected.git(repository, "worktree", "add", "--quiet", "--detach", str(tree), commit)
        try:
            subprocess.run(["uv", "sync", "--locked", "--extra", "test", "--quiet"], cwd=tree, check=True)
            yield tree
        finally:
            affected.git(repository, "worktree", "remove", "--force", str(tree))
    finally:
        shutil.rmtree(folder)


def update(repository: Path, commit: str, workers: int, everything: bool) -> int:
    """Bring the map to `commit` and report; the return value is the process's exit code."""
    where = affected.map_path(repository)
    tracked = set(affected.git(repository, "ls-tree", "-r", "--name-only", "-z", commit).split("\0")) - {""}
    current = [path for path in sorted(tracked) if affected.is_test_file(path)]
    old = None if everything else affected.recorded(repository)[0]
    kept = {} if old is None else {test: found for test, found in old["tests"].items() if test in current}
    if old is not None and old["commit"] == commit and len(kept) == len(current):
        print(f"the test map is up to date at {commit[:8]}")
        return 0
    started = time.monotonic()
    with checked_out(repository, commit) as tree:
        if old is None:
            chosen = current
        else:
            differing, before, now = affected.changes(tree, old["commit"])
            chosen = sorted(affected.select(old["tests"], differing, before, now, affected.reader(tree))[0])
        # Longest first, so the last workers are not left waiting on one long file.
        chosen.sort(key=lambda test: -kept[test]["seconds"] if test in kept else float("-inf"))
        runs = record(tree, chosen, workers)
        scopes: dict[str, set[str]] = {}

        def names(path: str) -> set[str]:
            if path not in scopes:
                scopes[path] = set(affected.scopes((tree / path).read_text(encoding="utf-8")))
            return scopes[path]

        folders = affected.folders(tracked)
        entries = {run.test: entry(run, tracked, folders, names) for run in runs if run.passed}
    tests = {test: found for test, found in kept.items() if test not in chosen} | entries
    fresh = where.with_name(where.name + ".new")
    fresh.write_text(json.dumps({"commit": commit, "tests": dict(sorted(tests.items()))}, separators=(",", ":")), encoding="utf-8")
    os.replace(fresh, where)
    print(f"recorded {len(runs)} of {len(current)} test files at {commit[:8]} in {time.monotonic() - started:.0f} s, {workers} at a time")
    for run in runs:
        if run.flaky:
            print(f"FLAKY {run.test} failed once and passed when run again; the failure:\n{textwrap.indent(run.output[-4000:], '    ')}")
        if not run.passed:
            print(f"FAILED {run.test}\n{run.output[-4000:]}")
    return 1 if any(not run.passed for run in runs) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Record the test map that `pytest --affected` picks from.")
    parser.add_argument("--commit", required=True, help="the commit to record, such as the deploy branch")
    parser.add_argument("--workers", required=True, type=int, help="how many test files run at the same time")
    parser.add_argument("--all", action="store_true", help="record every test file, not only those the changes since the last recording can affect")
    args = parser.parse_args()
    repository = Path(affected.git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    commit = affected.git(repository, "rev-parse", "--verify", f"{args.commit}^{{commit}}").strip()
    with open(f"{affected.map_path(repository)}.lock", "w") as lock:
        try:
            # A full recording waits its turn; any other is run again soon enough.
            fcntl.flock(lock, fcntl.LOCK_EX if args.all else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another recording is running")
            return 0
        return update(repository, commit, args.workers, args.all)


if __name__ == "__main__":
    sys.exit(main())
