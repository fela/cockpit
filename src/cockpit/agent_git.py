"""Git run by Cockpit, outside any agent's sandbox, in a folder an agent can write: the repository's config there may
name programs, which git would run as Cockpit."""

from __future__ import annotations

import subprocess

# core.fsmonitor runs on any index refresh, hooks on checkout and commit, and log.showSignature runs gpg.program on
# every signed commit `git log` shows. In a partial clone git fetches a missing object from the remote the config
# names, through its core.sshCommand; GIT_NO_LAZY_FETCH (git 2.45, ignored before) makes that a failure. No call
# through here shows a diff, so diff drivers and textconv never run; filter drivers run on checkout, which
# `without_filters` covers.
GIT = (
    "env", "GIT_NO_LAZY_FETCH=1",
    "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "log.showSignature=false",
)  # fmt: skip


def without_filters(repo: str) -> list[str]:
    """`-c` options that empty every filter driver `repo`'s config names, for a git command that writes out files.
    A driver marked required then fails the command rather than run."""
    listed = subprocess.run(
        [*GIT, "-C", repo, "config", "-z", "--name-only", "--get-regexp", r"^filter\..*\.(smudge|clean|process)$"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if listed.returncode not in (0, 1):  # 1: no filter driver set
        raise RuntimeError(f"reading the filter drivers of {repo} failed: {listed.stderr.strip()}")
    return [option for name in listed.stdout.split("\0") if name for option in ("-c", f"{name}=")]
