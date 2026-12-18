"""Sessions' slow commands run on a second machine, the offload host, so this machine's cores stay with the
sessions (SPEC BG-29).

A session runs a command it expects to be slow, such as a full test suite, as `cockpit-offload 'COMMAND'`. When the
command runs one of the slow programs below in a checkout the setup's [offload] names, and every other part of it
only changes folder or reads its output, it goes to the offload host. Any other command runs here, with a line
saying why.

There, `cockpit-offload` copies the checkout, without its git-ignored files other than installed packages, to the
same path on the offload host, which has the same user, home folder and tools, then runs the command with this
shell's PATH and streams its output. It copies back the files the command wrote and ends with the command's exit
code. When the host cannot be reached it says so, records a page
error for the sweep, and runs the command here.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from cockpit import agent_git, config, db, page_errors

WRAPPER_NAME = "cockpit-offload"
# The programs whose runs may go to the offload host: test runners, bun, npm, and node and Python scripts. A program
# that acts outside the checkout's files, such as git, keeps the command here, since what it does there would be lost.
HEAVY = frozenset({"pytest", "py.test", "bun", "npm", "node", "python"})
# bun's and npm's commands that may go: those that test or build the checkout. Others, such as `bun install` or
# `npm ci` (whose packages stay on the host) or `bun -e` (which runs code of its own), keep the command here.
PACKAGE_COMMANDS = {"bun": frozenset({"test", "run", "build"}), "npm": frozenset({"test", "run"})}
# What may sit beside a slow program in one command: changing folder, and reading or printing its output.
BESIDE = frozenset({
    "cd", "echo", "printf", "true", "pwd", "date", "sleep", "tail", "head", "grep", "wc", "sort", "uniq", "cut", "tr",
    "tee", "cat", "ls", "export",
})  # fmt: skip
# A command may start with a `set` that only switches these shell options on, as `set -euo pipefail;` does: sessions
# write it so a failed run still ends with an error when its output goes through `| tail`. It is matched on the
# command's own text, before quotes are read away, so a quoted operator or a program named `set` cannot pass as it.
SET_OPTIONS_ON = re.compile(
    r"[ \t\n]*set(?:[ \t]+(?:-[eux]+|-[eux]*o[ \t]+(?:pipefail|errexit|nounset|xtrace)))+[ \t]*(?:;|&&|\n)"
)
# Programs that start the next word as the command: they are read past to the program they run. Each has the
# options that take the next word as their value, and a pattern for the options that stand alone. Any other option
# (such as env -S, which runs a command of its own) keeps the command here.
WRAPPERS = {
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, r"--preserve-status|--foreground|-v|--verbose|--signal=.+|--kill-after=.+|-[sk].+"),
    "env": ({"-u", "--unset"}, r"-i|--ignore-environment|--unset=.+|-u.+"),
    "nice": ({"-n", "--adjustment"}, r"-n.+|--adjustment=.+|-\d+"),
    "time": (set(), r"-p"),
    "stdbuf": ({"-i", "-o", "-e"}, r"-[ioe].+|--(input|output|error)=.+"),
}  # fmt: skip
# Python's options before -m or a script: those that take a value, and a pattern for those that stand alone. Any
# other (such as -c, which runs code of its own) keeps the command here.
PYTHON_OPTIONS_WITH_VALUES = {"-W", "-X"}
PYTHON_OPTIONS_ALONE = r"-[BEIOPSbdqsuv]+|-W.+|-X.+"
# The device files a command may name that are the same on both machines and hold nothing to copy back.
DEVICES = (Path("/dev/null"), Path("/dev/stdout"), Path("/dev/stderr"), Path("/dev/tty"), Path("/dev/fd"))
UV_RUN_OPTIONS_WITH_VALUES = {"--extra", "--group", "--with", "--python", "-p", "--package", "--env-file", "--index"}
# The variables the command sees there besides those it sets itself; any other it reads keeps it here.
FORWARDED = (
    "PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "CLAUDE_JOB_DIR", "PLAYWRIGHT_MODULE", "BROWSER_EXECUTABLE",
    "NO_COLOR", "FORCE_COLOR", "COLUMNS",
)  # fmt: skip
# Folders the offload host holds as this machine does: its tool installs (scripts/offload-host.sh copies them).
TOOLCHAINS = tuple(
    config.HOME / part for part in (".bun", ".local/bin", ".local/share/uv", ".local/share/fnm", ".cache/ms-playwright")
)
SEPARATORS = frozenset({"&&", "||", ";", "|", "|&", "\n"})
REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<", ">&"})
SHELL_PUNCTUATION = "();<>|&\n"
# The lock files every run shares. Sandboxed Codex threads may write this folder (SPEC BG-29).
CONTROL_DIR = config.HOME / ".cache" / "cockpit-offload"
# The socket of the one connection every copy and run outside a sandbox reuses; it closes after ten idle minutes.
# No sandboxed thread can write here, so none can put its own socket where such a run looks for the connection.
SOCKET_DIR = config.HOME / ".cache" / "cockpit-offload-ssh"
CONNECT_SECONDS = 15
# Copies leave out caches; a main checkout's copy leaves out its worktrees, which are copied one by one as used.
# The `p` lets a cache go with a folder the copy removes there. Without it the caches inside a `.venv` this checkout
# lacks would hold that `.venv` there as an empty shell, which uv refuses to use.
CACHES = ("--filter=-p __pycache__", "--filter=-p .pytest_cache")
WORKTREES = "--exclude=/.claude/worktrees/"
# The git-ignored folders a copy keeps: the installed packages the command runs with. Every other git-ignored file,
# such as a secret, local data or media, stays here.
KEPT_IGNORED = frozenset({"node_modules", ".venv"})
# What never comes back: the repository, installed packages and caches are the host's own copies.
NOT_COPIED_BACK = (".git", ".venv", "node_modules", "__pycache__", ".pytest_cache")
# rsync's limit on a filter pattern's length in bytes (its MAXPATHLEN, 4096 on Linux).
RULE_LIMIT = 4096
TAG = "[cockpit offload]"
# rsync's error lines for a source file or folder it may not read.
UNREADABLE = re.compile(
    r'rsync: \[sender\] (?:send_files failed to open "(?P<file>.+)"|opendir "(?P<folder>.+)" failed)'
    r": Permission denied \(13\)"
)
# rsync writes a byte its locale cannot print, such as each byte of "é" under LC_ALL=C, as a backslash, "#" and three
# octal digits.
ESCAPED_BYTE = re.compile(rb"\\#([0-7]{3})")
VANISHED_TRIES = 3


class OffloadError(Exception):
    """The offload host could not take the command."""


class RsyncError(OffloadError):
    """An rsync copy failed, with its exit code and error output."""

    def __init__(self, message: str, code: int, stderr: str) -> None:
        super().__init__(message)
        self.code = code
        self.stderr = stderr


@dataclass(frozen=True)
class Plan:
    """What one command needs on the offload host."""

    host: str
    # The checkouts it reads, main checkouts first, each copied whole.
    roots: tuple[Path, ...]
    # The checkouts it runs in, which stay locked while it runs.
    ran_in: tuple[Path, ...]
    # Files and folders outside the checkouts it names (under /tmp or the session's job folder): copied there when
    # they exist, and back afterwards.
    extras: tuple[Path, ...]
    # The main checkouts among the roots, whose copies leave out their worktrees.
    mains: tuple[Path, ...]


def _tokens(command: str) -> list[str] | None:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=SHELL_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    # A comment can hide the rest of its line, and what follows on the next one, from this reading.
    return None if any(token.startswith("#") for token in tokens) else tokens


def _segments(tokens: list[str]) -> list[list[str]] | None:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in SEPARATORS:
            segments.append([])
        elif token and all(char in SHELL_PUNCTUATION for char in token) and token not in REDIRECTS:
            return None  # a subshell, a heredoc or an operator this reading does not know
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _checkout(folder: Path) -> tuple[Path, Path] | None:
    """The checkout `folder` is in, and that checkout's main checkout."""
    try:
        result = subprocess.run(
            [*agent_git.GIT, "-C", str(folder), "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            capture_output=True, text=True, timeout=5, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = result.stdout.split("\n")
    if result.returncode != 0 or len(lines) < 2:
        return None
    top = Path(lines[0])
    common = Path(lines[1])
    return (top, common.parent) if common.name == ".git" else None


def _in_repository(folder: Path) -> bool:
    """Whether `folder` is in a git repository of any kind, such as a checkout, a submodule or a repository's own
    folder; True when git cannot tell."""
    try:
        result = subprocess.run(
            [*agent_git.GIT, "-C", str(folder), "rev-parse", "--git-dir"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.returncode == 0 or "not a git repository" not in result.stderr


def _holds_repositories(root: Path, main: bool) -> bool:
    """Whether checkout `root` holds a submodule or another repository that is not git-ignored, where git's listing
    of ignored files stops; True when git cannot tell. A main checkout's worktrees do not count: its copy leaves them
    out."""
    try:
        staged = subprocess.run(
            [*agent_git.GIT, "-C", str(root), "ls-files", "-z", "--stage"], capture_output=True, timeout=30, check=False
        )
        others = subprocess.run(
            [*agent_git.GIT, "-C", str(root), "ls-files", "-z", "--others", "--exclude-standard"],
            capture_output=True, timeout=30, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return True
    if staged.returncode != 0 or others.returncode != 0:
        return True
    if any(entry.startswith(b"160000 ") for entry in staged.stdout.split(b"\0")):
        return True  # a submodule, whether or not .gitmodules names it
    # git lists another repository among the untracked files as its folder, ending in /.
    return any(
        name.endswith(b"/") and not (main and name.startswith(b".claude/worktrees/"))
        for name in others.stdout.split(b"\0")
    )


def _expand(word: str, env: Mapping[str, str]) -> str:
    """`word` with ~ and the variables `env` holds filled in, as the shell would; others stay as $NAME."""
    word = re.sub(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))", lambda m: env.get(m[1] or m[2], m[0]), word)
    return os.path.expanduser(word)


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _program(words: list[str]) -> tuple[str, list[str]] | None:
    """The program a command runs and its arguments, read past variable settings and the programs that start it."""
    while words and re.match(r"[A-Za-z_]\w*=", words[0]):
        words = words[1:]
    while words:
        name = os.path.basename(words[0])
        if name in WRAPPERS:
            with_values, alone = WRAPPERS[name]
            words = words[1:]
            while words and (words[0].startswith("-") or (name == "env" and re.match(r"[A-Za-z_]\w*=", words[0]))):
                if words[0] in with_values:
                    words = words[2:]
                elif words[0].startswith("-") and not re.fullmatch(alone, words[0]):
                    return None
                else:
                    words = words[1:]
            if name == "timeout":
                words = words[1:]  # the duration
        elif name == "uv" and words[1:2] == ["run"]:
            words = words[2:]
            while words and words[0].startswith("-"):
                if words[0] in {"--directory", "--project"} or words[0].startswith(("--directory=", "--project=")):
                    return None
                words = words[2:] if words[0] in UV_RUN_OPTIONS_WITH_VALUES else words[1:]
        elif re.fullmatch(r"python3?(\.\d+)?", name):
            words = words[1:]
            while words and words[0].startswith("-") and words[0] != "-m":
                if words[0] in PYTHON_OPTIONS_WITH_VALUES:
                    words = words[2:]
                elif re.fullmatch(PYTHON_OPTIONS_ALONE, words[0]):
                    words = words[1:]
                else:
                    return None
            if not words:
                return None
            if words[0] != "-m":
                return "python", words  # a script: the first word is its path
            if len(words) < 2:
                return None
            words = words[1:]
        else:
            return name, words[1:]
    return None


def plan(command: str, cwd: Path, env: Mapping[str, str], offload: config.Offload) -> Plan | None:
    """What `command`, run in `cwd`, needs on the offload host; None when it runs here."""
    if any(mark in command for mark in ("$(", "`", "<(", ">(")):
        return None
    options_on = SET_OPTIONS_ON.match(command)
    tokens = _tokens(command[options_on.end() :] if options_on else command)
    segments = _segments(tokens) if tokens is not None else None
    if not segments:
        return None
    set_here = {match.group(1) for token in tokens or [] if (match := re.match(r"([A-Za-z_]\w*)=", token))}
    read = set(re.findall(r"\$\{?([A-Za-z_]\w*)", command))
    if read - set(FORWARDED) - set_here:
        return None
    job = env.get("CLAUDE_JOB_DIR")
    allowed_extras = [Path("/tmp"), *([Path(job)] if job else [])]
    folder = cwd
    folders = [cwd]
    paths: list[Path] = []
    named: list[Path] = []  # every word, read as a path from its folder
    heavy = False
    for segment in segments:
        words: list[str] = []
        for index, token in enumerate(segment):
            if index and segment[index - 1] in REDIRECTS:
                if segment[index - 1] != ">&" or not (token.isdigit() or token == "-"):
                    target = _expand(token, env)
                    if "$" in target:
                        return None
                    paths.append(folder / target)
            elif token in REDIRECTS:
                if words and words[-1].isdigit():
                    words.pop()  # the file descriptor of `2>`
            else:
                words.append(token)
        found = _program(words)
        if found is None:
            return None
        name, args = found
        if name in PACKAGE_COMMANDS and (not args or args[0] not in PACKAGE_COMMANDS[name]):
            return None
        if name == "node" and (not args or args[0].startswith("-") or args[0] == "inspect"):
            # node runs a script; an option such as -e runs code of its own, --env-file reads secrets, and the
            # debugger reads this keyboard.
            return None
        if name in HEAVY:
            heavy = True
        elif name not in BESIDE:
            return None
        for word in words:
            value = word.split("=", 1)[1] if "=" in word and not word.startswith(("/", "~")) else word
            expanded = _expand(value, env)
            if "$" in expanded:
                return None
            named.append(Path(os.path.normpath(folder / expanded)))
            if expanded.startswith("/") or ".." in Path(expanded).parts:
                paths.append(folder / expanded)
        if name == "cd":
            target = _expand(args[0], env) if args else str(config.HOME)
            folder = Path(os.path.normpath(folder / target))
            folders.append(folder)
    if not heavy:
        return None
    roots: list[Path] = []
    mains: list[Path] = []
    ran_in: list[Path] = []
    repos = {repo.resolve() for repo in offload.repos}
    for place in folders:
        found_checkout = _checkout(place)
        if found_checkout is None or found_checkout[1].resolve() not in repos:
            return None
        top, main = found_checkout
        for root in (main, top):
            if root not in roots:
                roots.append(root)
        if main not in mains:
            mains.append(main)
        if top not in ran_in:
            ran_in.append(top)
    # A copy would take a nested repository's git-ignored files along.
    if any(_holds_repositories(root, root in mains) for root in roots):
        return None
    # A main checkout's copy leaves out its worktrees, so a word naming a worktree the command does not run in, such
    # as a script there, would read a stale copy or none.
    tops = [root for root in roots if root not in mains]
    for path in named:
        if any(_inside(path, main / ".claude" / "worktrees") for main in mains) and not any(
            _inside(path, top) for top in tops
        ):
            return None
    extras: list[Path] = []
    for raw in paths:
        path = Path(os.path.normpath(raw))
        if any(_inside(path, root) for root in roots) or any(_inside(path, tool) for tool in TOOLCHAINS):
            continue
        if not _inside(path, config.HOME) and not _inside(path, Path("/tmp")):
            if any(_inside(path, device) for device in DEVICES) or (path.exists() and not os.access(path, os.W_OK)):
                continue  # a system path such as /dev/null or /usr/bin/python3: the same on both machines
            return None  # a file the command may write, such as /var/tmp/x.xml or /dev/shm/x, which would not come back
        if any(_inside(root, path) for root in roots) or not any(
            _inside(path, allowed) and path != allowed for allowed in allowed_extras
        ):
            return None
        anchor = next((parent for parent in (path, *path.parents) if parent.name == "node_modules"), path)
        if os.path.realpath(anchor) != str(anchor):
            return None  # it goes through a symlink, so copying it could reach a folder the command does not name
        # Extras are copied whole, so one inside a repository would take its git-ignored files along. git looks up
        # from the named path's folder, which covers node_modules above it, unless a link on the way leads elsewhere.
        folder = next(parent for parent in (path, *path.parents) if os.path.isdir(parent))
        if os.path.realpath(folder) != str(folder) or _in_repository(folder):
            return None
        if anchor not in extras:
            extras.append(anchor)
    return Plan(host=offload.host, roots=tuple(roots), ran_in=tuple(ran_in), extras=tuple(extras), mains=tuple(mains))


def _lock_file(name: str) -> IO[str]:
    """Open the lock file `name`. Sandboxed Codex threads may write CONTROL_DIR (SPEC BG-29), so a link one of them
    left there is refused and nothing is truncated: a run outside the sandbox would otherwise empty the link's target."""
    CONTROL_DIR.mkdir(parents=True, exist_ok=True)
    return os.fdopen(os.open(CONTROL_DIR / f"{name}.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w")


@contextlib.contextmanager
def _lock(name: str) -> Iterator[None]:
    with _lock_file(name) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _ssh_options() -> tuple[str, ...]:
    """The options of every ssh call. A run outside a sandbox keeps its connection's socket in SOCKET_DIR. A run in
    a Codex thread's sandbox is refused there and keeps its socket in CONTROL_DIR, the one folder it may write."""
    try:
        SOCKET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=SOCKET_DIR):
            sockets = SOCKET_DIR
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        sockets = CONTROL_DIR
    # A connection that stops answering ends after about a minute, so no copy or run waits on it, or keeps a
    # checkout locked, for longer.
    return (
        "-o", f"ControlPath={sockets}/%C", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
    )  # fmt: skip


def _connect(host: str) -> None:
    """Open the shared connection to `host`, unless it is open already."""
    with _lock("connect"):
        check = subprocess.run(
            ["ssh", *_ssh_options(), "-O", "check", host], capture_output=True, timeout=CONNECT_SECONDS, check=False
        )
        if check.returncode == 0:
            return
        # The connection goes to the background, so its output goes to a file: a pipe would stay open as long as it.
        with tempfile.TemporaryFile() as errors:
            try:
                opened = subprocess.run(
                    ["ssh", *_ssh_options(), "-o", "ControlMaster=yes", "-o", "ControlPersist=600",
                     "-o", f"ConnectTimeout={CONNECT_SECONDS}", "-f", "-N", host],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, timeout=CONNECT_SECONDS * 2, check=False,
                    start_new_session=True,
                    # Every session's runs share it, so it names none: Cockpit stops what a finished session left
                    # running by the session id in its environment (leftovers.py).
                    env={name: value for name, value in os.environ.items() if name != "CLAUDE_CODE_SESSION_ID"},
                )  # fmt: skip
            except subprocess.TimeoutExpired as exc:
                raise OffloadError(f"ssh to {host} did not connect within {CONNECT_SECONDS * 2} s") from exc
            if opened.returncode != 0:
                errors.seek(0)
                raise OffloadError(f"ssh to {host} failed: {errors.read().decode(errors='replace').strip()}")


def _rsync(*args: str, retry_vanished: bool) -> None:
    """Copy with rsync. With `retry_vanished`, a copy that saw source files vanish runs again, up to three times."""
    for _ in range(VANISHED_TRIES if retry_vanished else 1):
        result = subprocess.run(
            ["rsync", "-a", "--timeout=120", "-e", shlex.join(["ssh", *_ssh_options()]), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        # rsync exits 24 when its only trouble was source files that vanished during the copy, such as the lock
        # files git makes and removes in a live checkout. The receiver keeps its older copy of a listed file that
        # vanished before it was sent, so the copy runs again: the next file list leaves that file out and
        # --delete removes it there.
        if result.returncode != 24 or not retry_vanished:
            break
        print(
            f"{TAG} Copying again, as files vanished during the copy: {result.stderr.strip()}",
            file=sys.stderr,
            flush=True,
        )
    if result.returncode != 0:
        raise RsyncError(
            f"rsync {' '.join(args[-2:])} failed ({result.returncode}): {result.stderr.strip()}",
            result.returncode,
            result.stderr,
        )


def _unreadable(error: RsyncError, folder: Path) -> list[str] | None:
    """The files inside `folder` its copy left out because the sender could not read them, or None when anything else
    went wrong, including `folder` itself being unreadable."""
    if error.code != 23:
        return None
    lines = error.stderr.strip().splitlines()
    if not lines or not lines[-1].startswith("rsync error: some files/attrs were not transferred"):
        return None
    matches = [UNREADABLE.fullmatch(line) for line in lines[:-1]]
    if not matches or not all(matches):
        return None
    named = [match["file"] or match["folder"] for match in matches if match]
    paths = [_rsync_path(text) for text in named]
    if not all(path != folder and path.is_relative_to(folder) for path in paths):
        return None
    # As rsync wrote them, so a name with a newline or a terminal control character stays escaped in the notice.
    return named


def _rsync_path(text: str) -> Path:
    """The path rsync named in an error line, with its escaped bytes restored."""
    return Path(os.fsdecode(ESCAPED_BYTE.sub(lambda match: bytes([int(match[1], 8)]), os.fsencode(text))))


def _hold(root: Path) -> IO[str]:
    """Lock `root` against other offloaded commands that copy it; closing the returned file unlocks it."""
    handle = _lock_file(f"root-{hashlib.sha1(str(root).encode()).hexdigest()[:16]}")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"{TAG} Waiting for another command that uses {root} to finish.", file=sys.stderr, flush=True)
        fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _left_here(root: Path) -> list[str]:
    """The git-ignored files and folders in `root` a copy leaves out, relative to `root`; folders end in /."""
    listed = subprocess.run(
        [*agent_git.GIT, "-C", str(root), "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
        capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    if listed.returncode != 0:
        raise OffloadError(f"listing the git-ignored files in {root} failed: {listed.stderr.decode(errors='replace')}")
    names = [os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]
    return [name for name in names if not KEPT_IGNORED & set(Path(name).parts)]


def _ignored(root: Path, names: list[str]) -> list[str]:
    """The names among `names`, relative to `root`, that git ignores in `root`."""
    checked = subprocess.run(
        [*agent_git.GIT, "-C", str(root), "check-ignore", "-z", "--stdin"],
        input=b"\0".join(os.fsencode(name) for name in names), capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    if checked.returncode not in (0, 1):
        raise OffloadError(
            f"checking the git-ignored files in {root} failed: {checked.stderr.decode(errors='replace')}"
        )
    return [os.fsdecode(name) for name in checked.stdout.split(b"\0") if name]


def _hidden(names: list[str]) -> bytes:
    """rsync rules, one per name, that keep each name out of the copy and remove an earlier copy of it there."""
    # A rule matches its pattern's wildcards, so a name's wildcard characters are escaped to match only themselves.
    # rsync reads a backslash as an escape only in a pattern that has a wildcard, so other names stay as they are.
    escaped = (re.sub(r"([\\*?\[])", r"\\\1", name) if re.search(r"[*?\[]", name) else name for name in names)
    patterns = [os.fsencode(f"/{name}") for name in escaped]
    for pattern in patterns:
        # rsync drops a longer pattern with only a warning, and would then copy the file.
        if len(pattern) >= RULE_LIMIT:
            raise OffloadError(f"the git-ignored path {pattern[:100]!r}… is too long for rsync to leave out")
    return b"".join(b"-s " + pattern + b"\0" for pattern in patterns)


def _push(work: Plan) -> None:
    for root in work.roots:
        skip = (WORKTREES,) if root in work.mains else ()
        left = _left_here(root)
        # A git-ignored file made between git's listing and rsync's scan is copied, so the listing runs again after
        # the copy, and a copy with the new names removes such files there.
        for _ in range(VANISHED_TRIES):
            with tempfile.NamedTemporaryFile("wb") as rules:
                rules.write(_hidden(left))
                rules.flush()
                # The rules hide the git-ignored files from the sending side only, so --delete removes them there.
                _rsync(
                    "--delete", "--mkpath", *CACHES, *skip, "--from0", f"--filter=merge {rules.name}", f"{root}/",
                    f"{work.host}:{root}/", retry_vanished=True,
                )  # fmt: skip
            new = set(_left_here(root)) - set(left)
            if not new:
                break
            left = [*left, *sorted(new)]
        else:
            raise OffloadError(f"git-ignored files kept appearing in {root} during the copy: {', '.join(sorted(new))}")
    for extra in work.extras:
        if extra.is_dir():
            _rsync("--delete", "--mkpath", f"{extra}/", f"{work.host}:{extra}/", retry_vanished=True)
        elif extra.exists():
            _rsync("--mkpath", str(extra), f"{work.host}:{extra}", retry_vanished=True)


def _changed_there(work: Plan, root: Path, marker: str) -> list[str]:
    """The files in `root` on the host that changed after `marker` was made, relative to `root`."""
    prune = [part for name in NOT_COPIED_BACK for part in ("-name", name, "-prune", "-o")]
    if root in work.mains:
        prune += ["-path", "./.claude/worktrees", "-prune", "-o"]
    # -cnewer reads the time a file last changed on disk, which a command cannot set back, as a copy that keeps
    # its source's modification time does.
    find = ["find", ".", *prune, "(", "-type", "f", "-o", "-type", "l", ")", "-cnewer", marker, "-print0"]
    listed = subprocess.run(
        ["ssh", *_ssh_options(), work.host, f"cd {shlex.quote(str(root))} && {shlex.join(find)}"],
        capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    if listed.returncode != 0:
        raise OffloadError(f"listing the changed files in {root} failed: {listed.stderr.decode(errors='replace')}")
    return [os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]


def _pull(work: Plan, marker: str, copied_at: int) -> bool:
    """Copy back the files the command changed there, keeping any that changed here meanwhile, and any git-ignored
    file that exists here: the copy there left it out, so the command saw it missing and its version is a new one.
    Returns whether such a git-ignored file was kept."""
    try:
        return _pull_changed(work, marker, copied_at)
    finally:
        # The files are back or the error is already on its way; a marker that stays there is an empty file.
        _remove_marker(work, marker)


def _remove_marker(work: Plan, marker: str) -> None:
    try:
        removed = subprocess.run(
            ["ssh", *_ssh_options(), work.host, f"rm -f {shlex.quote(marker)}"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
    else:
        if removed.returncode == 0:
            return
        failure = f"exit {removed.returncode}: {removed.stderr.decode(errors='replace').strip()}"
    print(
        f"{TAG} The empty file {marker} stays on {work.host}: removing it failed ({failure}).",
        file=sys.stderr, flush=True,
    )  # fmt: skip


def _pull_changed(work: Plan, marker: str, copied_at: int) -> bool:
    kept_ignored = False
    for root in work.roots:
        changed = _changed_there(work, root, marker)
        kept = [
            name for name in changed if os.path.lexists(root / name) and (root / name).lstat().st_mtime_ns > copied_at
        ]
        if kept:
            print(
                f"{TAG} These files changed here while the command ran there, so this machine's version stays:"
                f" {', '.join(kept)}",
                file=sys.stderr, flush=True,
            )  # fmt: skip
        # A file the command wrote in a folder where this machine has a file or a link of that name would replace it.
        blocked = [
            name
            for name in changed
            if name not in kept
            and any(
                (root / parent).is_symlink() or ((root / parent).exists() and not (root / parent).is_dir())
                for parent in Path(name).parents
                if parent != Path(".")
            )
        ]
        if blocked:
            print(
                f"{TAG} These files the command wrote there sit in a folder that is a file or a link here, so they stay"
                f" there: {', '.join(blocked)}",
                file=sys.stderr, flush=True,
            )  # fmt: skip
        staying = {*kept, *blocked}
        present = [name for name in changed if name not in staying and os.path.lexists(root / name)]
        ignored = set(_ignored(root, present)) if present else set()
        if ignored:
            kept_ignored = True
            shown = sorted(ignored)
            more = f" and {len(shown) - 5} more" if len(shown) > 5 else ""
            print(
                f"{TAG} These git-ignored files the command wrote there exist here already, so this machine's versions"
                f" stay: {', '.join(shown[:5])}{more}. Run the command here to rewrite them.",
                file=sys.stderr, flush=True,
            )  # fmt: skip
        wanted = [name for name in changed if name not in staying and name not in ignored]
        if wanted:
            with tempfile.NamedTemporaryFile("wb") as listing:
                listing.write(b"\0".join(os.fsencode(name) for name in wanted))
                listing.flush()
                # Every listed file changed there, so each is copied even when its size and time look the same.
                # The command has ended there, so a listed file that vanishes is a surprise worth failing on.
                _rsync(
                    "--from0", f"--files-from={listing.name}", "--ignore-times", f"{work.host}:{root}/", f"{root}/",
                    retry_vanished=False,
                )  # fmt: skip
    for extra in work.extras:
        extra.parent.mkdir(parents=True, exist_ok=True)
        try:
            _rsync(
                "--update", "--ignore-missing-args", f"{work.host}:{extra}", f"{extra.parent}/", retry_vanished=False
            )
        except RsyncError as exc:
            # Tests make files and folders unreadable on purpose in a temporary folder the command names, such as
            # pytest's --basetemp. Those files stay there; everything else in it came back.
            unreadable = _unreadable(exc, extra)
            if unreadable is None:
                raise
            print(
                f"{TAG} These files the command left unreadable there stay there: {', '.join(unreadable)}",
                file=sys.stderr, flush=True,
            )  # fmt: skip
    return kept_ignored


def _remote_script(command: str, cwd: Path, env: Mapping[str, str], work: Plan, marker: str) -> str:
    """The script the host runs: the command in its own process group, which ends when the ssh to it ends."""
    exports = " ".join(shlex.quote(f"{name}={env[name]}") for name in FORWARDED if name in env)
    parents = " ".join(
        shlex.quote(str(path)) for path in (Path(marker).parent, *(extra.parent for extra in work.extras))
    )
    # A file the command names that is gone here goes there too, so the command never reads an earlier run's copy.
    gone = " ".join(shlex.quote(str(extra)) for extra in work.extras if not os.path.lexists(extra))
    return "\n".join([
        f"cd {shlex.quote(str(cwd))} || exit 1",
        *([f"rm -rf -- {gone} || exit 1"] if gone else []),
        f"mkdir -p {parents} && touch {shlex.quote(marker)} || exit 1",
        *([f"export {exports}"] if exports else []),
        "exec 3<&0",
        f"setsid bash -c {shlex.quote(command)} </dev/null & pid=$!",
        # Nothing comes on stdin: it ends when the ssh does, as when the session stops the command. The signals go to
        # the process too, which has no group of its own until setsid has made one.
        '{ while read -r _ <&3; do :; done; kill -TERM -- -"$pid" "$pid"; sleep 5; kill -KILL -- -"$pid" "$pid"; }'
        " >/dev/null 2>&1 &",
        "watch=$!",
        'wait "$pid"; code=$?',
        'kill "$watch" 2>/dev/null',
        # Whatever the command left running in its group ends with it.
        'kill -KILL -- -"$pid" 2>/dev/null',
        'exit "$code"',
    ])  # fmt: skip


def _record(place: str, message: str) -> None:
    """Say loudly that the offload failed, and put it on the sweep's list of errors to fix."""
    print(f"{TAG} {message}", file=sys.stderr, flush=True)
    try:
        conn = db.connect(config.DB_PATH)
        try:
            page_errors.record(conn, "offload", place, message, "", 1, db.now_iso(), False)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - the error above is already on screen; this one joins it
        print(f"{TAG} Could not record this error for the sweep either: {exc}", file=sys.stderr, flush=True)


def _here(command: str, cwd: Path) -> int:
    return subprocess.run(["bash", "-c", command], cwd=cwd, check=False).returncode


def _there(command: str, cwd: Path, env: Mapping[str, str], work: Plan) -> int | None:
    """Run `command` on the host and return its exit code; None when the checkout could not be copied there.
    A command that ended with 0 there returns 1 when a git-ignored file it wrote stayed at this machine's version.

    The checkouts the command runs in stay locked until their files are back, so no other run copies over them
    meanwhile; the checkouts it only reads are locked while they are copied."""
    held: dict[Path, IO[str]] = {}
    try:
        try:
            for root in sorted(work.roots):
                held[root] = _hold(root)
            started = time.monotonic()
            copied_at = time.time_ns()
            _connect(work.host)
            _push(work)
        except (OffloadError, OSError, subprocess.TimeoutExpired) as exc:
            _record("copy", f"Could not use {work.host}, so this runs here instead: {exc}")
            return None
        for root, handle in held.items():
            if root not in work.ran_in:
                handle.close()
        moved = " The `cd` in it changed folder there only." if "cd" in (_tokens(command) or []) else ""
        print(
            f"{TAG} Running on {work.host}, the machine that runs slow commands, from a copy of this checkout"
            f" ({time.monotonic() - started:.1f} s to copy).{moved}",
            file=sys.stderr, flush=True,
        )  # fmt: skip
        marker = f"{CONTROL_DIR}/run-{uuid.uuid4().hex}"
        script = _remote_script(command, cwd, env, work, marker)
        # stdin stays open and empty: when this process ends, ssh's stdin closes and the host stops the command.
        with subprocess.Popen(
            ["ssh", *_ssh_options(), work.host, f"bash -c {shlex.quote(script)}"], stdin=subprocess.PIPE
        ) as ssh:
            code = ssh.wait()
        if code == 255:
            print(
                f"{TAG} ssh ended with 255: the connection to {work.host} may have broken.", file=sys.stderr, flush=True
            )
        try:
            kept_ignored = _pull(work, marker, copied_at)
        except (OffloadError, OSError, subprocess.TimeoutExpired) as exc:
            _record("copy back", f"The command ran on {work.host}, but its files did not all come back: {exc}")
            return code or 1
        if kept_ignored and code == 0:
            print(
                f"{TAG} The command ended with exit code 0 on {work.host}, but the git-ignored files named above are"
                " still this machine's versions, not the ones the command wrote. cockpit-offload ends with exit code 1.",
                file=sys.stderr, flush=True,
            )  # fmt: skip
            return 1
        return code
    finally:
        for handle in held.values():
            handle.close()


def _venv_left_out(work: Plan) -> Path | None:
    """A `.venv` link in a checkout the command runs in whose target the copy leaves out, such as another worktree's
    `.venv`: on the host it would point at nothing."""
    tops = [root for root in work.roots if root not in work.mains]
    for top in work.ran_in:
        link = top / ".venv"
        if not link.is_symlink():
            continue
        target = Path(os.path.realpath(link))
        if not any(_inside(target, root) for root in tops) and not any(
            _inside(target, main) and not _inside(target, main / ".claude" / "worktrees") for main in work.mains
        ):
            return link
    return None


def run(command: str, cwd: Path, env: Mapping[str, str]) -> int:
    """Run `command` from `cwd` on the offload host when it can go there, else here; returns its exit code."""
    offload = config.setup().offload
    if offload is None:
        print(f"{TAG} This machine's setup names no offload host, so this runs here.", file=sys.stderr, flush=True)
        return _here(command, cwd)
    work = plan(command, cwd, env, offload)
    if work is None:
        print(
            f"{TAG} This runs here: it is not a test run, bun, npm, node or Python script in {', '.join(map(str, offload.repos))}"
            " (or a worktree of one) whose every part this check can read.",
            file=sys.stderr, flush=True,
        )  # fmt: skip
        return _here(command, cwd)
    link = _venv_left_out(work)
    if link is not None:
        print(
            f"{TAG} This runs here: {link} links to {os.path.realpath(link)}, which the copy to {work.host} leaves out."
            f" To run it there, replace the link with the checkout's own: `rm .venv && uv sync` in {link.parent}.",
            file=sys.stderr, flush=True,
        )  # fmt: skip
        return _here(command, cwd)
    code = _there(command, cwd, env, work)
    return _here(command, cwd) if code is None else code


def main() -> None:
    parser = argparse.ArgumentParser(
        prog=WRAPPER_NAME, description="Run a slow command on the offload host, or here when it cannot go there."
    )
    parser.add_argument("command", help="the command, as one shell string, run from the current folder")
    args = parser.parse_args()
    sys.exit(run(args.command, Path.cwd(), os.environ))
