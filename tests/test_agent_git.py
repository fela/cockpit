"""Git that Cockpit runs in a folder an agent can write runs none of the programs the repository's config names."""

import re
import subprocess
from pathlib import Path

import pytest

from cockpit import agent_git, offload, removals, sessions


def _repo_naming_programs(tmp_path: Path) -> tuple[Path, Path]:
    """A repository whose config names an fsmonitor, a hooks folder, a filter driver and a signature checker that
    `git log` runs on its signed commit, each of which touches a file in the returned folder when git runs it."""
    repo, ran = tmp_path / "repo", tmp_path / "ran"
    ran.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / ".gitattributes").write_text("*.txt filter=evil\n")
    (repo / "a.txt").write_text("x\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "first"], check=True)
    tree = subprocess.run([*git, "rev-parse", "HEAD^{tree}"], check=True, capture_output=True, text=True).stdout.strip()
    signed = (f"tree {tree}\nauthor t <t@t> 1700000000 +0000\ncommitter t <t@t> 1700000000 +0000\n"
              "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----\n\nfirst\n")
    commit = subprocess.run([*git, "hash-object", "-t", "commit", "-w", "--stdin"], input=signed, check=True,
                            capture_output=True, text=True).stdout.strip()
    subprocess.run([*git, "reset", "-q", commit], check=True)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name, script in [("fsmonitor", f"touch {ran}/fsmonitor"), ("hooks/post-checkout", f"touch {ran}/hook"),
                         ("smudge", f"touch {ran}/smudge; cat"), ("gpg", f"touch {ran}/gpg; cat >/dev/null; exit 1")]:
        (tmp_path / name).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / name).chmod(0o755)
    for key, value in [("core.fsmonitor", tmp_path / "fsmonitor"), ("core.hooksPath", hooks),
                       ("filter.evil.smudge", tmp_path / "smudge"), ("log.showSignature", "true"),
                       ("gpg.program", tmp_path / "gpg")]:
        subprocess.run([*git, "config", key, str(value)], check=True)
    return repo, ran


def test_plain_git_runs_the_programs_the_test_repository_names(tmp_path: Path) -> None:
    repo, ran = _repo_naming_programs(tmp_path)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(tmp_path / "plain"), "-b", "plain"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "ls-files", "--others"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%h"], check=True, capture_output=True)
    assert sorted(path.name for path in ran.iterdir()) == ["fsmonitor", "gpg", "hook", "smudge"]


def test_cockpits_git_runs_no_program_the_repository_config_names(tmp_path: Path) -> None:
    repo, ran = _repo_naming_programs(tmp_path)
    tree = tmp_path / "tree"
    removals._add_worktree({"path": str(tree), "repo": str(repo), "branch": "work", "commit": "HEAD"})
    assert (tree / "a.txt").read_text() == "x\n"
    assert removals.worktree(tree)["branch"] == "work"
    assert offload._checkout(tree) == (tree, repo)
    assert not offload._holds_repositories(repo, True)
    offload._left_here(repo)
    offload._ignored(repo, ["a.txt"])
    assert sessions._skill_version(str(tree), "2100-01-01T00:00:00Z", "text") != ""
    assert list(ran.iterdir()) == []


def test_a_restore_runs_no_filter_the_config_names_for_the_restored_branch_alone(tmp_path: Path) -> None:
    repo, ran = _repo_naming_programs(tmp_path)
    subprocess.run(["git", "-C", str(repo), "config", "--unset", "filter.evil.smudge"], check=True)
    for_work = tmp_path / "for-work.config"
    for_work.write_text(f'[filter "evil"]\n\tsmudge = {tmp_path / "smudge"}\n')
    subprocess.run(["git", "-C", str(repo), "config", "includeIf.onbranch:work.path", str(for_work)], check=True)
    tree = tmp_path / "tree"
    removals._add_worktree({"path": str(tree), "repo": str(repo), "branch": "work", "commit": "HEAD"})
    assert (tree / "a.txt").read_text() == "x\n"
    assert list(ran.iterdir()) == []


def test_a_restore_writes_files_in_the_restored_worktree_alone(tmp_path: Path) -> None:
    """With per-worktree config on, git takes a core.worktree from the shared config for every worktree."""
    repo, _ = _repo_naming_programs(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for key, value in [
        ("core.repositoryformatversion", "1"),
        ("extensions.worktreeConfig", "true"),
        ("core.worktree", str(elsewhere)),
    ]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    tree = tmp_path / "tree"
    removals._add_worktree({"path": str(tree), "repo": str(repo), "branch": "work", "commit": "HEAD"})
    assert (tree / "a.txt").read_text() == "x\n"
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("error", [RuntimeError("reading the filter drivers failed"), OSError("git did not start")])
def test_a_restore_whose_filters_cannot_be_read_leaves_no_worktree_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The next resume adds a worktree whose folder is missing, and takes one whose folder is there as restored."""
    repo, _ = _repo_naming_programs(tmp_path)

    def unreadable(repo: str) -> list[str]:
        raise error

    monkeypatch.setattr(agent_git, "without_filters", unreadable)
    tree = tmp_path / "tree"
    with pytest.raises(type(error), match=str(error)):
        removals._add_worktree({"path": str(tree), "repo": str(repo), "branch": "work", "commit": "HEAD"})
    assert not tree.exists()


GIT_VERSION = tuple(int(part) for part in re.findall(r"\d+", subprocess.run(
    ["git", "--version"], capture_output=True, text=True, check=True).stdout)[:2])  # fmt: skip


@pytest.mark.skipif(GIT_VERSION < (2, 45), reason="git before 2.45 has no GIT_NO_LAZY_FETCH")
def test_a_restore_in_a_partial_clone_fetches_no_missing_object(tmp_path: Path) -> None:
    """The fetch would run the ssh command the clone's config names."""
    origin, ran = tmp_path / "origin", tmp_path / "ran"
    ran.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    (origin / "a.txt").write_text("x\n")
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "first"], check=True)
    subprocess.run([*git, "config", "uploadpack.allowFilter", "true"], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-checkout", "--filter=blob:none", f"file://{origin}", str(clone)],
                   check=True, capture_output=True)  # fmt: skip
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\ntouch {ran}/ssh\nexit 1\n")
    ssh.chmod(0o755)
    subprocess.run(["git", "-C", str(clone), "remote", "set-url", "origin", "ssh://example.invalid/origin"], check=True)
    subprocess.run(["git", "-C", str(clone), "config", "core.sshCommand", str(ssh)], check=True)
    tree = tmp_path / "tree"
    with pytest.raises(RuntimeError, match="checking out its worktree"):
        removals._add_worktree({"path": str(tree), "repo": str(clone), "branch": "", "commit": "HEAD"})
    assert list(ran.iterdir()) == []
    assert not tree.exists()
