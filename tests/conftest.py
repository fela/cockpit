from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio.from_thread
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

try:
    import xdist  # noqa: F401
except ModuleNotFoundError as error:
    # Without the plugin pytest only says that `-n`, which pyproject.toml passes, is an unknown argument.
    raise ModuleNotFoundError("pytest-xdist is missing from this environment: run `uv sync --extra test`") from error

from cockpit import accounts, auth, codex, config, db, delivery, github, parts, permissions, sessions, spend
from cockpit.app import Settings, create_app
from cockpit.sessions import Listing, Session
from cockpit.views import read as read_view
from tests.affected import (  # noqa: F401
    GIT_REDIRECTS,
    pytest_addoption,
    pytest_configure_node,
    pytest_ignore_collect,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

# The tests' setup file (SPEC SCOPE-5) uses EMAIL for the account that signs in.
config.SETUP_PATH = Path(__file__).parent / "setup.toml"
ORIGIN = "https://cockpit.example.test"
PUBLIC_ORIGIN = "https://pages.example.test"
EMAIL = "sam@example.com"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
TOKEN = "t" * 40
COOKIE_KEY = b"k" * 32
SESSION_A = "11111111-1111-4111-8111-111111111111"
SESSION_B = "22222222-2222-4222-8222-222222222222"
CLAUDE_SETTINGS_TEXT = """{
  "model": "opus",
  "permissions": {
    "defaultMode": "auto",
    "allow": ["Bash(gh pr view *)"],
    "ask": ["Bash(git push *)"]
  },
  "autoMode": {
    "allow": ["$defaults", "Reading files anywhere under the home directory is fine."]
  }
}
"""
SPEC_TEXT = r"""# Spec

Intro paragraph.

## Requirements

| ID | Requirement | Origin | Strength | Status | Evidence | Last change | Comments |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ONE-1 | The tool does one thing. | User | Should | Live | 2026-01-04 09:00:00 "one thing" | 2026-01-04 created (Claude) |  |
| ONE-2 | A pipe \| inside a cell. | User | Could | Not done | "x" | 2026-01-04 created (Claude) |  |

## Notes

- First note.
- Second note.
"""
TESTS_PER_WORKER = 30
TEST_FUNCTION = re.compile(r"^\s*(?:async )?def test_", re.MULTILINE)


def tests_named(config: pytest.Config) -> int:
    """About how many tests the command line names, read from the files without importing them. A parametrized test
    counts once, and a file that `--affected` leaves out counts nothing."""
    total = 0
    for arg in config.args:
        target, _, test = arg.partition("::")
        path = config.invocation_params.dir / target
        if test:
            total += 1
        elif path.exists():  # pytest itself reports a path that is missing
            files = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
            total += sum(
                len(TEST_FUNCTION.findall(file.read_text())) for file in files if not pytest_ignore_collect(file, config)
            )
    return total


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """How many worker processes `-n auto` (set in pyproject.toml) starts: one for each TESTS_PER_WORKER tests named,
    at most one per processor, and none for a run too small to share. A worker starts Python and imports the app
    before its first test, so a file or two runs faster in this process. Runs with `-s` or `-k` stay in this process
    too: workers swallow what a test prints, and `-k` picks a few tests out of the files named."""
    if config.option.capture == "no" or config.option.keyword:
        return 0
    workers = min(os.cpu_count() or 1, tests_named(config) // TESTS_PER_WORKER)
    return workers if workers > 1 else 0


def make_session(
    session_id: str, pid: int | None, state: str = "blocked", cwd: str = "/", account: str = "personal"
) -> Session:
    return Session(
        id=session_id[:8],
        session_id=session_id,
        name=f"session {session_id[:4]}",
        state=state,
        pid=pid,
        status="idle" if pid else "",
        tempo="",
        job_state="",
        in_flight=[],
        cwd=cwd,
        detail="doing things",
        needs="pick A or B" if state == "blocked" else "",
        updated_at="2026-01-04T09:00:00Z",
        links=[],
        effort="",
        version="2.1.301" if pid else "",
        account=account,
    )


class FakeCache:
    def __init__(self, sessions: list[Session]) -> None:
        self.sessions = sessions
        self.warnings: list[str] = []
        self.account_problems: list[accounts.Problem] = []

    def get(self) -> list[Session]:
        return self.sessions

    def snapshot(self, wait: bool) -> Listing:
        return Listing(self.sessions, self.warnings, self.account_problems, frozenset(), db.now_iso())

    def invalidate(self) -> None:
        """Nothing to drop: tests set `sessions` directly."""


@dataclass
class FakeRunner:
    output: str = "backgrounded · abcd1234\n"
    returncode: int = 0
    calls: list[tuple[list[str], Path]] = field(default_factory=list)
    # The account each call ran on, by name, in the order of `calls`.
    accounts: list[str] = field(default_factory=list)

    def __call__(self, account: config.Account, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, cwd))
        self.accounts.append(account.name)
        if self.returncode == 0 and args[:3] == ["claude", "--bg", "--resume"] and "--fork-session" not in args:
            write_prompt(args[3], args[-1])
        return subprocess.CompletedProcess(args, self.returncode, stdout=self.output, stderr="")


def write_prompt(session_id: str, prompt: str) -> None:
    """Add `prompt` to the session's transcript as the prompt that starts its next turn, as a resumed session does.
    A slash command such as `/effort` starts no turn: the transcript gets its output instead, as a background
    session writes it."""
    paths = list(sessions.PROJECTS_DIR.glob(f"*/{session_id}.jsonl"))
    path = paths[0] if paths else sessions.PROJECTS_DIR / "-home-x" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if prompt.startswith("/"):
        entry = {
            "type": "user", "userType": "external", "entrypoint": "cli", "sessionKind": "bg", "timestamp": now,
            "message": {"role": "user", "content": f"<local-command-stdout>Ran {prompt}</local-command-stdout>"},
        }
    else:
        entry = {"type": "user", "message": {"role": "user", "content": prompt}, "timestamp": now}
    with path.open("a") as handle:
        handle.write(json.dumps(entry) + "\n")


@dataclass
class World:
    settings: Settings
    client: TestClient
    db_path: Path
    cache: FakeCache
    runner: FakeRunner
    deliverer: delivery.Deliverer
    checkout: Path
    exchange_result: dict[str, Any]
    spec_repo: Path
    claude_settings: Path
    claude_rate_limits: Path
    claude_state: Path
    spend_index: spend.SpendIndex
    codex_index: codex.CodexIndex

    def user(self) -> dict[str, str]:
        return {"origin": ORIGIN}

    def agent(self, name: str = "sweep") -> dict[str, str]:
        return {"authorization": f"Bearer {TOKEN}", "x-cockpit-as": name}


@pytest.fixture(autouse=True)
def no_stop_grace(monkeypatch) -> None:
    """The fake `claude` has no daemon to settle after a stop; the test that checks the wait sets it."""
    monkeypatch.setattr(delivery, "STOP_GRACE_SECONDS", 0)


@pytest.fixture(autouse=True)
def no_refusal_hold(monkeypatch) -> None:
    """A refusal shows at once, so a test sees its card right after reporting it; the tests of the hold set it."""
    monkeypatch.setattr(permissions, "HOLD_SECONDS", 0)
    monkeypatch.setattr(permissions, "HOLD_MAX_SECONDS", 0)


@pytest.fixture(autouse=True)
def claude_accounts(monkeypatch, tmp_path: Path) -> tuple[config.Account, config.Account]:
    """The Claude accounts are folders of the test's own, never this machine's: personal (the default one) and work,
    whose folder does not exist until a test makes it."""
    folder = tmp_path / "accounts"
    personal = config.Account(name="personal", letter="P", folder=folder / "claude", state=folder / "claude.json", default=True)
    work = config.Account(
        name="work", letter="W", folder=folder / "claude-work", state=folder / "claude-work" / ".claude.json", default=False
    )
    monkeypatch.setattr(config, "ACCOUNTS", (personal, work))
    return personal, work


@pytest.fixture(autouse=True)
def transcripts(monkeypatch, tmp_path: Path) -> Path:
    """Session transcripts come from a folder of the test's own, never from this machine's sessions."""
    folder = tmp_path / "projects"
    monkeypatch.setattr(sessions, "PROJECTS_DIR", folder)
    monkeypatch.setattr(sessions, "_usages", {})
    monkeypatch.setattr(sessions, "_error_stops", {})
    monkeypatch.setattr(sessions, "_session_logs", OrderedDict())
    monkeypatch.setattr(sessions, "_tail_answers", {})
    # Tests write a session's transcript right after looking for it; tests of the listing itself set their own time.
    monkeypatch.setattr(sessions, "TRANSCRIPTS_SECONDS", -1)
    return folder


@pytest.fixture(autouse=True)
def conversations_kept(monkeypatch) -> None:
    """Claude keeps every session's conversation, so a resume goes ahead without each test writing a transcript. A
    test of a deleted conversation puts sessions.has_conversation back."""
    monkeypatch.setattr(delivery, "has_conversation", lambda session_id: True)


@pytest.fixture
def others_pulls() -> set[str]:
    """The PRs someone other than the user opened: a test adds their refs (`owner/repo#n`)."""
    return set()


@pytest.fixture(autouse=True)
def merged_pulls(monkeypatch, others_pulls: set[str]) -> set[str]:
    """Whether a PR merged comes from this set, never from GitHub: a test adds the refs (`owner/repo#n`) it merged."""
    merged: set[str] = set()
    monkeypatch.setattr(github, "ask_merges", lambda refs: {
        ref: github.Merge(pull=True, merged=ref in merged, mine=ref not in others_pulls) for ref in refs
    })
    return merged


@pytest.fixture(autouse=True)
def own_claude_settings(monkeypatch, tmp_path: Path) -> None:
    """Provider detection reads the test's own settings."""
    monkeypatch.setattr(config, "CLAUDE_SETTINGS", tmp_path / "claude" / "settings.json")


@pytest.fixture(autouse=True)
def base_install(monkeypatch):
    """Tests run on the base install; the tests of an install's own part supply that part themselves."""
    monkeypatch.setattr(parts, "PACKAGE", "cockpit.no_such_package")
    setup_reader = config.setup
    setup_reader.cache_clear()
    yield
    setup_reader.cache_clear()


@pytest.fixture
def app_parts():
    """The install's parts: none in the base install, whose setup has no [hub] table and which lacks the private
    package; tests of a part supply what turns it on."""
    return parts.installed()


def use_hub(monkeypatch: pytest.MonkeyPatch, hub: config.HubSetup) -> None:
    """The setup, as read, gains this [hub] table."""
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, hub=hub))


@pytest.fixture
def hub_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The setup has a [hub] table whose key file exists: the hub part is on and reaches no hub, until a test supplies a
    stand-in (tests/fake_hub.py)."""
    key_file = tmp_path / "hub" / "management-key"
    key_file.parent.mkdir()
    key_file.write_text("k" * 32 + "\n")
    use_hub(monkeypatch, config.HubSetup(
        url="http://127.0.0.1:9", key_file=key_file, sign_in={}, restarts={}, tunnel_state=None,
    ))


def lose_the_hub_key() -> None:
    """The hub's key file goes missing after the server started with the hub's part: the part shows no hub."""
    config.setup().hub.key_file.unlink()


FAILED = pytest.StashKey[bool]()
FOLDER = pytest.StashKey[Path]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed:
        item.stash[FAILED] = True
    return report


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """pytest's folder for one test, which `pytest_runtest_teardown` below empties after a test that passed."""
    request.node.stash[FOLDER] = tmp_path
    return tmp_path


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, object, object]:
    """Empties the folder of a test that passed. A whole run's files take over a gigabyte, and keeping them on a slow
    disk doubled the run's time. A failed test's files stay to be looked at.

    The empty folder stays, so each test's path is one no earlier test had. Code that outlives its test, such as a
    thread that opens the database again by its path, then reaches its own old folder and never a later test's.

    This runs after every fixture's teardown, so that a function the test replaced, such as `Path.is_dir`, is the
    real one again."""
    result = yield
    if FOLDER in item.stash and FAILED not in item.stash:
        for each in item.stash[FOLDER].iterdir():
            if each.is_dir() and not each.is_symlink():
                # A test may leave a folder that nobody can read: pytest removes it with its older runs.
                shutil.rmtree(each, ignore_errors=True)
            else:
                # Code that outlives its test may remove a file first, as a closing database does with its side files.
                each.unlink(missing_ok=True)
    return result


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path: Path) -> None:
    """Code that opens Cockpit's database or link titles by their configured paths, such as `cockpit attach`, opens the
    test's own."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "configured.db")
    monkeypatch.setattr(config, "LINK_TITLES_PATH", tmp_path / "link-titles.json")


@pytest.fixture(autouse=True)
def unsynced_databases(monkeypatch) -> None:
    """Test databases skip syncing to disk on each commit. A test's database is thrown away with its folder, so a
    crash losing the last writes costs nothing."""
    connect = db.connect

    @functools.wraps(connect)
    def unsynced(path: Path) -> sqlite3.Connection:
        conn = connect(path)
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    monkeypatch.setattr(db, "connect", unsynced)


@pytest.fixture(scope="session")
def migrated_db(tmp_path_factory) -> Path:
    """A database with every migration applied, made once per test run; each `world` starts from a copy of it."""
    path = tmp_path_factory.mktemp("template") / "cockpit.db"
    conn = db.connect(path)
    conn.execute("PRAGMA synchronous = OFF")
    db.migrate(conn)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return path


@pytest.fixture(autouse=True)
def own_git_repos(monkeypatch) -> None:
    """Git commands in a test act on the test's own repos, whatever GIT_REDIRECTS the test run inherited."""
    for name in GIT_REDIRECTS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def one_event_loop(monkeypatch) -> Generator[None]:
    """A TestClient used outside a `with` block starts a thread and an event loop for every request. Each test's
    requests share one loop instead, started on the test's first request and stopped when the test ends; a client
    given its own `portal` keeps it."""
    loops = contextlib.ExitStack()
    portal: list[anyio.from_thread.BlockingPortal] = []

    @contextlib.contextmanager
    def shared_portal(client: TestClient) -> Generator[anyio.from_thread.BlockingPortal]:
        if client.portal is not None:
            yield client.portal
            return
        if not portal:
            portal.append(loops.enter_context(anyio.from_thread.start_blocking_portal(**client.async_backend)))
        yield portal[0]

    monkeypatch.setattr(TestClient, "_portal_factory", shared_portal)
    with loops:
        yield


@pytest.fixture(scope="session")
def spec_template(tmp_path_factory) -> Path:
    """The spec's checkout on the deploy branch and the bare remote that spec edits push to (SPEC CODE-7), made once
    per test run; `spec_repos` copies both for a test that needs them, so no test pays for git commands."""
    folder = tmp_path_factory.mktemp("spec-template")
    make_spec_template(folder)
    return folder


def make_spec_template(folder: Path) -> None:
    """Builds the spec template in `folder`. It runs before any test's own_git_repos, so its git commands get an
    environment without GIT_REDIRECTS themselves."""
    env = {name: value for name, value in os.environ.items() if name not in GIT_REDIRECTS}
    spec_repo = folder / "spec-repo"
    (spec_repo / "docs").mkdir(parents=True)
    (spec_repo / "docs" / "SPEC.md").write_text(SPEC_TEXT)
    spec_remote = folder / "spec-remote.git"
    # An empty --template leaves out git's sample hooks, which every test would otherwise copy and delete.
    subprocess.run(["git", "init", "-q", "--template=", "--bare", "-b", "main", str(spec_remote)], check=True,
                   capture_output=True, env=env)
    for command in (
        ["init", "-q", "--template=", "-b", "main"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.test"],
        ["add", "docs/SPEC.md"],
        ["commit", "-q", "-m", "spec"],
        ["remote", "add", "origin", str(spec_remote)],
        ["push", "-q", "-u", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(spec_repo), *command], check=True, capture_output=True, env=env)


@pytest.fixture(scope="session", autouse=True)
def shared_app_building() -> Generator[None]:
    """Each test builds its own app, and building the app's routes was most of a test's setup. Two parts of that
    work are put off or shared for the whole run:

    - A route is built when a test first uses it. FastAPI builds validators and a tree of dependencies for each of
      the app's routes, over two hundred of them, and a test requests a few. What finding a request's route takes
      (path, pattern, methods and name) is set at once; reading anything else of a route builds it as FastAPI
      does. One test for each kind of app a server starts builds every route (build_every_route below), so a
      route that cannot be built still fails.
    - The version hashes every file of the package; the package does not change during a run."""
    from fastapi import routing
    from starlette.routing import get_name

    from cockpit import app

    build_route = routing.APIRoute.__init__
    compile_path = functools.cache(routing.compile_path)
    building = threading.RLock()

    def route_later(route: Any, path: str, endpoint: Any, **options: Any) -> None:
        route.__dict__["_unbuilt"] = (path, endpoint, options)
        route.path = path
        route.endpoint = endpoint
        route.name = get_name(endpoint) if options.get("name") is None else options["name"]
        route.path_regex, route.path_format, route.param_convertors = compile_path(path)
        route.methods = {method.upper() for method in options.get("methods") or ["GET"]}

    def route_now(route: Any, name: str) -> Any:
        # Python calls this for an attribute the route lacks, which is every attribute route_later left out.
        with building:
            unbuilt = route.__dict__.pop("_unbuilt", None)
            if unbuilt is not None:
                path, endpoint, options = unbuilt
                build_route(route, path, endpoint, **options)
        if name in route.__dict__:
            return route.__dict__[name]
        raise AttributeError(f"{type(route).__name__!r} object has no attribute {name!r}")

    build_version = app.build_version
    package_version = build_version(app.PACKAGE_DIR)

    def shared_version(package_dir: Path) -> str:
        return package_version if package_dir == app.PACKAGE_DIR else build_version(package_dir)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(routing.APIRoute, "__init__", route_later)
        patch.setattr(routing.APIRoute, "__getattr__", route_now, raising=False)
        patch.setattr(app, "build_version", shared_version)
        yield


def build_every_route(app: FastAPI) -> set[str]:
    """Builds every route of this app, as FastAPI does when the server starts, and returns their paths. A route FastAPI
    cannot build raises here; in any other test it would raise only when a request first reached it
    (shared_app_building)."""
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    for route in routes:
        assert route.dependant.call is route.endpoint and callable(route.app)
    return {route.path for route in routes}


@pytest.fixture
def spec_repos(tmp_path: Path, spec_template: Path) -> None:
    """A private checkout and remote for tests that read or edit the spec."""
    spec_repo = tmp_path / "spec-repo"
    shutil.copytree(spec_template / "spec-repo", spec_repo, symlinks=True)
    shutil.copytree(spec_template / "spec-remote.git", tmp_path / "spec-remote.git", symlinks=True)
    git_config = spec_repo / ".git" / "config"
    git_config.write_text(git_config.read_text().replace(str(spec_template), str(tmp_path)))


@pytest.fixture
def app_db(tmp_path: Path, migrated_db: Path) -> Path:
    path = tmp_path / "cockpit.db"
    shutil.copyfile(migrated_db, path)
    path.chmod(0o600)
    return path


@pytest.fixture
def world(tmp_path: Path, app_db: Path, app_parts) -> World:
    checkouts = tmp_path / "checkouts"
    checkout = checkouts / "app"
    (checkout / ".git").mkdir(parents=True)
    google = auth.GoogleClient(client_id="client-id", client_secret="s" * 24)
    spec_repo = tmp_path / "spec-repo"
    claude_settings = tmp_path / "claude" / "settings.json"
    claude_settings.parent.mkdir()
    claude_settings.write_text(CLAUDE_SETTINGS_TEXT)
    claude_settings.chmod(0o600)
    claude_state = tmp_path / "claude.json"
    claude_state.write_text(json.dumps({"projects": {}}))
    claude_state.chmod(0o600)
    exchange_result: dict[str, Any] = {}
    settings = Settings(
        db_path=app_db,
        token=TOKEN,
        cookie_key=COOKIE_KEY,
        google=google,
        email=EMAIL,
        origin=ORIGIN,
        public_origin=PUBLIC_ORIGIN,
        checkouts_dir=checkouts,
        sweep_cwd=tmp_path,
        sweep_prompt="run a sweep",
        spec_repo=spec_repo,
        spec_branch="main",
        # Created by the skills tests that need it (test_skills.py).
        skills_repo=tmp_path / "skills-repo",
        skills_folder="skills",
        skills_branch="skills",
        claude_settings=claude_settings,
        claude_rate_limits=tmp_path / "claude" / "rate-limits.json",
        claude_accounts=config.ACCOUNTS,

        codex=str(tmp_path / "codex-command"),
        claude=[sys.executable, str(FAKE_CLAUDE), str(tmp_path / "accounts" / "claude")],
        attach="claude attach {session}",
        exchange=lambda client, code, redirect, verifier: exchange_result,
        secrets_dir=tmp_path / "secrets",
        secret_key=tmp_path / "secret-key",
        signins_dir=tmp_path / "signins",
    )
    cache = FakeCache([make_session(SESSION_A, pid=None, cwd=str(tmp_path))])
    runner = FakeRunner()
    deliverer = delivery.Deliverer(
        db_path=settings.db_path,
        sockets_dir=tmp_path / "socks",
        run=runner,
        trust=lambda account, cwd: delivery.trust_checkout(checkouts, claude_state, cwd),
        lookup=lambda session_id: next((s for s in cache.sessions if s.session_id == session_id), None),
        short_id_to_uuid=lambda account, short_id: SESSION_B,
        pick=lambda: (config.ACCOUNTS[0], "the only account in use"),
        listed=cache.get,
        checkouts_dir=checkouts,
    )
    spend_index = spend.SpendIndex(tmp_path / "projects")
    codex_index = codex.CodexIndex((tmp_path / "codex",))
    expires = int(time.time()) + 3600

    # The app is built before the test starts, so its startup (opening the database, failing messages a restart left
    # mid-delivery) runs on the fixture's state and not on what the test then writes.
    client = TestClient(create_app(settings, deliverer, cache, spend_index, codex_index, app_parts, read_view), base_url=ORIGIN)
    client.cookies.set(auth.SESSION_COOKIE, auth.session_cookie_value(COOKIE_KEY, EMAIL, expires))
    return World(
        settings, client, settings.db_path, cache, runner, deliverer, checkout, exchange_result, spec_repo, claude_settings,
        settings.claude_rate_limits,
        claude_state,
        spend_index,
        codex_index,
    )


@pytest.fixture
def anonymous(world: World) -> TestClient:
    client = TestClient(world.client.app, base_url=ORIGIN, follow_redirects=False)
    return client


@pytest.fixture
def visitor(world: World) -> TestClient:
    """Someone with a public page's link, at the address public pages open on."""
    return TestClient(world.client.app, base_url=PUBLIC_ORIGIN, follow_redirects=False)
