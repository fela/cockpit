"""Where Cockpit keeps its files and how it is reached.

What differs between installs (SPEC SCOPE-5) is in one setup file, CONFIG_DIR/setup.toml:
the user's name, the Google account that may sign in, the page's address, the folders
Cockpit works in, the commands it shows and the user's timezone. The people the morning
briefing follows are set on the page (briefing.py). A missing file or required key stops Cockpit at start
with an error that names it. `docs/setup.example.toml` shows every key. The install's parts (parts.py) may read tables
of their own from the same file.

One user can run more than one Cockpit side by side, such as one for work and one for personal projects (SPEC
SCOPE-7). Each is an instance with a name, set by COCKPIT_INSTANCE and by nothing else, and keeps everything of its
own: its setup file, database, port, service, and its Claude and Codex folders, so the sessions, sign-ins and usage of
one never show in the other. Without COCKPIT_INSTANCE, Cockpit uses the folders a single Cockpit has always used.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cockpit.parts import TableReader, model_routes, setup_tables

HOME = Path.home()
# A named instance's name: a lowercase letter, then lowercase letters and digits. "work" is taken, as ~/.claude-work
# is the unnamed instance's second Claude folder.
INSTANCE_NAME = re.compile(r"[a-z][a-z0-9]{0,19}")
RESERVED_INSTANCES = frozenset({"work"})


class InstanceError(ValueError):
    """COCKPIT_INSTANCE is not a name an instance can have."""


def find_instance(environ: Mapping[str, str]) -> str:
    """The instance this process belongs to (SPEC SCOPE-7): COCKPIT_INSTANCE, or "" for the unnamed one."""
    named = environ.get("COCKPIT_INSTANCE", "")
    if named and (not INSTANCE_NAME.fullmatch(named) or named in RESERVED_INSTANCES):
        raise InstanceError(f"COCKPIT_INSTANCE must be a lowercase letter followed by up to 19 lowercase letters or"
                            f" digits, and not {', '.join(sorted(RESERVED_INSTANCES))}: {named!r}")
    return named


INSTANCE = find_instance(os.environ)
# What the instance's folders and service names end in: "" for the unnamed instance, else "-<name>".
SUFFIX = f"-{INSTANCE}" if INSTANCE else ""
DATA_DIR = HOME / ".local" / "share" / f"cockpit{SUFFIX}"
DB_PATH = DATA_DIR / "cockpit.db"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP_DAYS = 7


def deploy_lock(data_dir: Path) -> Path:
    """The lock a deploy holds while it replaces the installed code, given an instance's data folder, with its folder
    made: the unnamed instance's for every instance, since instances may share one virtualenv (SPEC SCOPE-7)."""
    path = data_dir.parent / "cockpit" / "deploy.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


CONFIG_DIR = HOME / ".config" / f"cockpit{SUFFIX}"
TOKEN_PATH = CONFIG_DIR / "token"
LOCAL_LOGIN_PATH = CONFIG_DIR / "local-login-token"
COOKIE_KEY_PATH = CONFIG_DIR / "cookie-key"
GOOGLE_CLIENT_PATH = CONFIG_DIR / "google-oauth-client.json"
SETUP_PATH = CONFIG_DIR / "setup.toml"
# The secrets the user hands sessions from a step (SPEC MSG-15), a file each, readable only by this user.
SECRETS_DIR = CONFIG_DIR / "secrets"
# The key those secrets are encrypted with, kept in the data folder, apart from them (secret_files.py).
SECRET_KEY_PATH = DATA_DIR / "secret-key"
# Connector sign-ins waiting for the address the user pastes on the card (connector_signin.py), a file each.
SIGNINS_DIR = CONFIG_DIR / "signins"
# Titles for card links that carry none, by URL, which the user may keep (store._chip_titles).
LINK_TITLES_PATH = CONFIG_DIR / "link-titles.json"
LISTEN_HOST = "127.0.0.1"
# The port the server listens on unless the setup file's `port` names another, as a second instance's must.
DEFAULT_PORT = 8790
# Each live Claude Code session listens on <pid>.sock here.
SOCKETS_DIR = (Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "cc-socks"
               if sys.platform == "linux" else Path(f"/tmp/cc-socks-{os.getuid()}"))
SWEEP_PROMPT = (
    "Use the cockpit skill, read its references/sweep.md, and run a full sweep (section \"Sweep\"): check every"
    " source, decide what has priority, and get the top items ready."
)
# The instance's first Claude folder: Claude's own default, ~/.claude, for the unnamed instance, else ~/.claude-<name>.
CLAUDE_HOME = HOME / f".claude{SUFFIX}"
# The user's Claude Code settings: the allow lists the page reads and changes.
CLAUDE_SETTINGS = CLAUDE_HOME / "settings.json"
# The Claude rate limits and account the user's status line saves (usage.py), one record per account.
CLAUDE_RATE_LIMITS = CLAUDE_HOME / "rate-limits.json"
# Claude Code's native installer puts each release in ~/.local/share/claude/versions/<version> and points this
# command at the newest one.
CLAUDE_COMMAND = HOME / ".local" / "bin" / "claude"
# The model every Claude session's own conversation runs on: Cockpit starts sessions and explains calls with it, and
# the page warns about a session that answers on any other (SPEC SESSION-20). A full name rather than an alias such
# as `opus`, which Claude Code points at whichever model is newest, so a change of model is a change here.
MAIN_MODEL = "claude-opus-5-6"
# What the user may pick for a new session (SPEC SESSION-22), per provider: its models as (full name, label), the
# default first, and its reasoning efforts, the default named apart. Claude's default is MAIN_MODEL at high effort
# (SESSION-2); Codex's is the first model listed below, also at high effort, at Standard speed.
SESSION_OPTIONS: dict[str, dict[str, Any]] = {
    "claude": {
        "models": [(MAIN_MODEL, "Opus 5.6"), ("claude-opus-5-5", "Opus 5.5"), ("claude-fable-5-2", "Fable 5.2"),
                   ("claude-sonnet-5-6", "Sonnet 5.6"), ("claude-haiku-5-5", "Haiku 5.5")],
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "effort": "high",
    },
    "codex": {
        "models": [("gpt-6.3-astra", "GPT-6.3 Astra"), ("gpt-6.2-sol", "GPT-6.2 Sol"), ("gpt-6.1-terra", "GPT-6.1 Terra"),
                   ("gpt-6-luna", "GPT-6 Luna"), ("gpt-6.2-astra", "GPT-6.2 Astra")],
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "effort": "high",
    },
    # The ACP agents (acp_agent.py, SPEC SESSION-30) pick no effort. "default" uses the CLI's own model choice.
    # For Antigravity ("gemini"), db.session_models also adds the models reported for the signed-in Google account.
    "gemini": {
        "models": [("gemini-4-neon", "Gemini 4 Neon"), ("default", "Default")],
        "efforts": [],
        "effort": None,
    },
    "grok": {
        "models": [("default", "Default")],
        "efforts": [],
        "effort": None,
    },
}
# The efforts a model takes beyond its provider's list above, as `codex debug models` listed them.
MODEL_EXTRA_EFFORTS: dict[str, list[str]] = {
    "gpt-6.3-astra": ["ultra", "persistent"],
    "gpt-6.2-sol": ["ultra"],
    "gpt-6.2-astra": ["ultra"],
    "gpt-6.1-terra": ["ultra"],
}
# When each model came out, as published by its maker. The model picker counts a recent release towards recommending it
# and sorts newest first (SPEC SESSION-22); a model missing here, such as "default", sorts last.
MODEL_RELEASED: dict[str, str] = {
    "claude-opus-5-5": "2026-09-22",
    "claude-sonnet-5-5": "2026-09-28",
    "claude-haiku-5-5": "2026-10-07",
    "claude-fable-5-2": "2026-11-09",
    "claude-opus-5-6": "2026-12-21",
    "claude-sonnet-5-6": "2026-12-21",
    "gpt-6-luna": "2026-09-22",
    "gpt-6.1-terra": "2026-10-26",
    "gpt-6.2-sol": "2026-11-17",
    "gpt-6.2-astra": "2026-11-17",
    "gpt-6.3-astra": "2026-12-11",
    "gemini-4-carbon": "2026-11-10",
    "gemini-4-hydrogen": "2026-11-12",
    "gemini-4-neon": "2026-11-18",
}
# Every provider a session can run on, and what the page and messages call each. Claude and Codex have integrations
# of their own; the others are driven over the Agent Client Protocol (ACP_PROVIDERS, acp_agent.py).
PROVIDERS = ("claude", "codex", "gemini", "grok")
PROVIDER_NAMES = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini", "grok": "Grok"}
ACP_PROVIDERS = ("gemini", "grok")


def session_efforts(provider: str, model: str) -> list[str]:
    """The reasoning efforts `model` takes, in rising order."""
    return SESSION_OPTIONS[provider]["efforts"] + MODEL_EXTRA_EFFORTS.get(model, [])


def session_speeds(provider: str, model: str) -> list[dict[str, str]]:
    """The speeds supported by this model; Ultrafast also needs an eligible provider account."""
    if provider != "codex":
        return []
    ultrafast = model in ("gpt-6.2-sol", "gpt-6.2-astra")
    fast_multiplier = "2×" if ultrafast or model == "gpt-6.3-astra" else "2.5×"
    speeds = [
        {"name": "standard", "label": "Standard", "hint": "default"},
        {"name": "fast", "label": "Fast", "hint": f"{fast_multiplier} included usage"},
    ]
    if ultrafast:
        speeds.append({"name": "ultrafast", "label": "Ultrafast", "hint": "6× included usage · Pro $500"})
    return speeds


def validate_speed(provider: str, model: str, speed: str | None) -> None:
    if speed is not None and speed not in [each["name"] for each in session_speeds(provider, model)]:
        raise ValueError(f"{provider} model {model} offers no speed {speed}")


def codex_model(model: str, speed: str) -> str:
    """The model name sent to Codex, including any route this install reserves for its speed."""
    return model_routes().get(("codex", model, speed), model)


@dataclass(frozen=True)
class Account:
    """One Claude subscription signed in on this machine, in a config folder of its own (SPEC SESSION-17).

    The folder holds the account's sign-in (.credentials.json), its background daemon, its jobs folder and so
    its `claude agents` list. Its state file (.claude.json) names the signed-in account (`oauthAccount`) and
    records per checkout whether the user trusts it.
    """

    # What the page and the logs call it.
    name: str
    # The one letter a new session's account button shows (SPEC SESSION-22): W for work, P for personal.
    letter: str
    folder: Path
    state: Path
    # The instance's first account: always in use, the one the others link their shared entries to, and where a
    # retired account's sessions resume.
    default: bool

    @property
    def jobs(self) -> Path:
        return self.folder / "jobs"

    @property
    def claude_default(self) -> bool:
        """Whether the folder is Claude's own default, ~/.claude: `claude` runs there with CLAUDE_CONFIG_DIR unset, and
        on macOS its sign-in is the Keychain's unnamed one. Set to ~/.claude, Claude reads ~/.claude/.claude.json
        instead of ~/.claude.json, which holds no trust. Only the unnamed instance's first account uses it."""
        return self.default and not INSTANCE


def instance_accounts(instance: str, home: Path) -> tuple[Account, ...]:
    """The Claude accounts of `instance`. Both are signed in at once; the first is used alone until the second folder
    holds a sign-in. The unnamed instance's are Claude's default folder and ~/.claude-work, which
    scripts/second-account.sh sets up; a named instance's are ~/.claude-<name> and ~/.claude-<name>-2."""
    if not instance:
        return (
            Account(name="personal", letter="P", folder=home / ".claude", state=home / ".claude.json", default=True),
            Account(name="work", letter="W", folder=home / ".claude-work", state=home / ".claude-work" / ".claude.json",
                    default=False),
        )
    first, second = home / f".claude-{instance}", home / f".claude-{instance}-2"
    return (
        Account(name=instance, letter=instance[0].upper(), folder=first, state=first / ".claude.json", default=True),
        Account(name=f"{instance}2", letter="2", folder=second, state=second / ".claude.json", default=False),
    )


ACCOUNTS = instance_accounts(INSTANCE, HOME)
# What every account shares with the default one: a symlink in its folder to the same entry in the default folder.
# Transcripts and auto-memory, the permission rules and hooks Cockpit writes, skills, plugins, agents and the
# status line script, which writes every account's usage into CLAUDE_RATE_LIMITS. The rest stays per folder.
SHARED_ENTRIES = ("projects", "settings.json", "skills", "plugins", "agents", "statusline-command.sh")
# The shared entries another folder holds as a bind mount of the ~/.claude entry instead of a symlink. Claude Code
# asks before every write through a symlink that leads outside the session's folders, and allow rules cannot
# open it, so with projects as a symlink every auto-memory write on another account raises a dialog (SPEC PERM-15).
MOUNTED_ENTRIES = ("projects",)

# The Codex accounts signed in on this machine, one folder (CODEX_HOME) each, with its own sign-in (auth.json),
# session files and weekly limit (SPEC SESSION-10). ~/.codex is Codex's default; a folder that does not exist
# counts no use. A named instance's are ~/.codex-<name> and ~/.codex-<name>-2.
CODEX_HOMES = (HOME / f".codex{SUFFIX}", HOME / f".codex{SUFFIX}-2")


def account(name: str) -> Account:
    """The account called `name`; an unknown name is a fault in Cockpit."""
    found = next((each for each in ACCOUNTS if each.name == name), None)
    if found is None:
        raise LookupError(f"no Claude account {name!r}; config.ACCOUNTS has {', '.join(a.name for a in ACCOUNTS)}")
    return found


class SetupError(Exception):
    """The setup file is missing, or a key in it is missing or wrong."""


@dataclass(frozen=True)
class Offload:
    """A second machine that runs the slow commands sessions hand to `cockpit-offload`, so they leave this one's cores
    to the sessions (SPEC BG-29)."""

    # Its SSH host, as this machine's SSH setup names it. It has the same user, home folder and tools.
    host: str
    # The main checkouts whose commands may run there, with every worktree of each.
    repos: tuple[Path, ...]


@dataclass(frozen=True)
class HubSetup:
    """The model hub (CLIProxyAPI) this machine's sessions send their model traffic through, which the Usage page shows
    and runs ([hub], SPEC UI-81)."""

    # The hub's address as this machine reaches it, such as http://127.0.0.1:8317, without a trailing /.
    url: str
    # The file holding the hub's management key. Cockpit runs without the hub when the file is missing as it starts.
    key_file: Path
    # The command that signs a new account of each provider into the hub and prints the provider's sign-in link, by
    # provider from HUB_SIGN_INS; a provider without one gets no Add account button.
    sign_in: dict[str, tuple[str, ...]]
    # The command behind each restart button, by name from HUB_RESTARTS ("hub" restarts the hub's service, "tunnel"
    # the connection this machine reaches it through); a restart without one gets no button.
    restarts: dict[str, tuple[str, ...]]
    # The command that prints the state of the connection to the hub in systemd's word ("active" when it is up), for
    # a hub reached through a tunnel; None when nothing is checked.
    tunnel_state: tuple[str, ...] | None


@dataclass(frozen=True)
class FlashcardsSetup:
    """The user's flashcards, which Next up asks between steps and the Cards page lists ([flashcards], SPEC FLASH,
    docs/FLASHCARDS.md)."""

    # The git checkout holding the cards, one Markdown file per card in a folder per deck.
    cards: Path
    # The decks whose new cards come without the daily limit (SPEC FLASH-12), such as decks the user fills a few
    # cards at a time.
    unlimited_decks: frozenset[str]
    # The key of the item that takes the user's "Ask for a change" comments on a card (SPEC FLASH-18).
    change_item: str


# The providers whose accounts the hub signs in, and the restarts the Usage page offers.
HUB_SIGN_INS = ("codex", "claude")
HUB_RESTARTS = ("hub", "tunnel")


@dataclass(frozen=True)
class Setup:
    """One install's user and folders, read from the setup file."""

    # What the page and the messages to sessions call the user.
    name: str
    # The one Google account that may sign in on the page.
    email: str
    # The page's address, as the browser reaches it.
    origin: str
    # The folder of checkouts: offered as a new session's folder, and where the sweep session runs.
    checkouts: Path
    # The checkout whose docs/SPEC.md the spec page shows and commits to.
    spec_repo: Path
    # The checkout every session on this machine loads the user's skills from; the skills page edits them there.
    skills_repo: Path
    # The skills' folder inside skills_repo, a folder per skill holding its SKILL.md.
    skills_folder: str
    # The branch of skills_repo an edit on the skills page pulls first and pushes to.
    skills_branch: str
    # The command a terminal on the user's computer runs to open a session; {session} stands for its id.
    attach: str
    # The user's timezone: the morning briefing is ready at BRIEFING_HOUR there.
    timezone: ZoneInfo
    # The tables the install's parts read, by table name, each as its reader returned it.
    parts: dict[str, Any]
    auth_mode: str = "google"
    providers: tuple[str, ...] = ("claude",)
    # The optional features this install turns on, by name from FEATURES (SPEC SCOPE-6); none by default.
    features: tuple[str, ...] = ()
    default_provider: str = "claude"
    codex_command: str = "codex"
    claude_sockets_dir: str = ""
    # The branch of spec_repo that `cockpit deploy` installs and restarts the service on; "" turns deploy off.
    deploy_branch: str = ""
    # The address public pages open at (SPEC API-5), a host of their own where nobody signs in; "" turns them off.
    public_origin: str = ""
    # Accounts the user can use up before their week resets: address to the time (seconds) that stops mattering (SPEC UI-75).
    last_use: dict[str, float] = field(default_factory=dict)
    # The Claude accounts (ACCOUNTS, by name) taken out of use for good (accounts.retired, SPEC UI-78).
    retired_accounts: tuple[str, ...] = ()
    # The machine that runs sessions' slow commands ([offload], SPEC BG-29); None runs them here.
    offload: Offload | None = None
    # The model hub the Usage page shows ([hub], SPEC UI-81); None leaves every hub view out.
    hub: HubSetup | None = None
    # The user's flashcards ([flashcards], SPEC FLASH); None leaves flashcards out.
    flashcards: FlashcardsSetup | None = None
    # The loopback port the server listens on; a second instance needs one of its own (SPEC SCOPE-7).
    port: int = DEFAULT_PORT


PATH_KEYS = {"checkouts", "spec_repo", "skills_repo"}
# Optional features an install can turn on in its setup's `features` list (SPEC SCOPE-6).
FEATURES = ("reopen", "weekly_digest", "settings_page")


def _public_hostname(path: Path, hostname: str | None) -> str | ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not hostname or not hostname.isascii() or not re.fullmatch(r"[A-Za-z0-9_.:-]+", hostname):
        raise SetupError(f"{path}: origin and public_origin must use plain ASCII hostnames; use punycode for international names")
    name = hostname.rstrip(".").lower()
    if not name:
        raise SetupError(f"{path}: origin and public_origin must name a host")
    try:
        return ipaddress.ip_address(name)
    except ValueError as exc:
        if ":" in name or re.fullmatch(r"(?:0x[0-9a-f]*|[0-9]+)", name.rsplit(".", 1)[-1]):
            raise SetupError(f"{path}: origin and public_origin must use standard IPv4 or IPv6 address spelling") from exc
    return name


def validate_public_origin(path: Path, public_origin: str, origin: str, auth_mode: str) -> None:
    """A page anyone can open runs on a host of its own, never Cockpit's, so a hostile one can't pose as Cockpit."""
    if auth_mode == "local":
        raise SetupError(f"{path}: local mode has no public pages, so leave public_origin out")
    # urlsplit lowercases hostnames, which turns some non-ASCII letters, such as the Kelvin sign, into ASCII ones.
    if not origin.isascii() or not public_origin.isascii():
        raise SetupError(f"{path}: origin and public_origin must use plain ASCII hostnames; use punycode for international names")
    try:
        parts = urlsplit(public_origin)
        port = parts.port
    except ValueError as exc:
        raise SetupError(f"{path}: public_origin has an invalid host or port: {exc}") from exc
    try:
        origin_parts = urlsplit(origin)
        origin_port = origin_parts.port
    except ValueError as exc:
        raise SetupError(f"{path}: origin has an invalid host or port: {exc}") from exc
    if (parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None or port == 0 or "%" in parts.hostname):
        raise SetupError(f"{path}: public_origin must be an https:// address with a plain hostname and without credentials, a path or a trailing /")
    if origin_parts.username is not None or origin_parts.password is not None or origin_port == 0:
        raise SetupError(f"{path}: origin must use an address without URL credentials and with a valid port")
    public_host = _public_hostname(path, parts.hostname)
    if public_host == _public_hostname(path, origin_parts.hostname):
        raise SetupError(f"{path}: public_origin must be a different host from origin, so a public page can't pose as Cockpit")
    # The server compares the address with the browser's literal Origin header.
    if isinstance(public_host, ipaddress.IPv6Address):
        host = f"[{public_host}]"
    elif isinstance(public_host, ipaddress.IPv4Address):
        host = str(public_host)
    else:
        host = parts.hostname
    canonical = f"https://{host}" + (f":{port}" if port not in (None, 443) else "")
    if public_origin != canonical:
        raise SetupError(f"{path}: public_origin must be written as browsers send it: {canonical}")


def read_setup(path: Path, tables: dict[str, TableReader]) -> Setup:
    """The setup in `path`, checked: every key present, no unknown key, each value in its form. `tables` are the
    parts' tables, each checked by its own reader."""
    if not path.is_file():
        raise SetupError(f"no setup file at {path}; copy docs/setup.example.toml there and fill in every key")
    try:
        values: dict[str, Any] = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise SetupError(f"{path} is not valid TOML: {exc}") from exc
    keys = [field.name for field in fields(Setup) if field.name != "parts"]
    taken = sorted(set(tables) & {*keys, "parts"})
    if taken:
        raise ValueError(f"a part's setup table has the name of a setup key: {', '.join(taken)}")
    if "team" in values:
        raise SetupError(
            f"{path}: the team is set on Cockpit's page now: copy your [[team]] tables somewhere, remove them "
            "from this file, and paste the people into the question Cockpit asks on its first page"
        )
    optional = {
        "auth_mode", "providers", "default_provider", "codex_command", "claude_sockets_dir", "deploy_branch",
        "public_origin", "last_use", "retired_accounts", "offload", "hub", "flashcards", "features", "port",
    }
    missing = [key for key in keys if key not in values and key not in optional]
    unknown = sorted(set(values) - set(keys) - set(tables))
    if missing or unknown:
        problems = [f"missing {', '.join(missing)}" if missing else "", f"unknown {', '.join(unknown)}" if unknown else ""]
        raise SetupError(f"{path}: {'; '.join(problem for problem in problems if problem)} (docs/setup.example.toml lists every key)")
    part_tables = {name: read(path, values.pop(name, None)) for name, read in tables.items()}
    values = {"auth_mode": "google", "providers": ["claude"], "default_provider": "claude",
              "codex_command": "codex", "claude_sockets_dir": "", "deploy_branch": "", "public_origin": "",
              "last_use": {}, "retired_accounts": [], "offload": None, "hub": None, "flashcards": None, "features": [],
              "port": DEFAULT_PORT,
              **values}
    may_be_empty = {"claude_sockets_dir", "deploy_branch", "public_origin"}
    wrong = [key for key in keys
             if key not in {"providers", "last_use", "retired_accounts", "offload", "hub", "flashcards", "features", "port"}
             and (not isinstance(values[key], str) or (not values[key].strip() and key not in may_be_empty))]
    if wrong:
        raise SetupError(f"{path}: {', '.join(wrong)} must be text that is not empty")
    try:
        timezone = ZoneInfo(values["timezone"])
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SetupError(f"{path}: timezone must be a zone name such as Europe/Berlin, not {values['timezone']!r}") from exc
    paths = {key: Path(values[key]).expanduser() for key in PATH_KEYS if values[key]}
    relative = [key for key, value in paths.items() if not value.is_absolute()]
    if relative:
        raise SetupError(f"{path}: {', '.join(relative)} must be absolute paths or start with ~/")
    if "@" not in values["email"]:
        raise SetupError(f"{path}: email must be a Google account's address, such as you@example.com")
    if values["auth_mode"] not in {"local", "google"}:
        raise SetupError(f"{path}: auth_mode must be local or google")
    port = values["port"]
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise SetupError(f"{path}: port must be a number from 1024 to 65535, such as {DEFAULT_PORT}")
    # The unnamed instance keeps the port a single Cockpit always had; a second instance takes another one.
    if not INSTANCE and port != DEFAULT_PORT:
        raise SetupError(f"{path}: port must be {DEFAULT_PORT} without COCKPIT_INSTANCE; only a named instance, which"
                         " runs beside the unnamed one, takes another port")
    if values["auth_mode"] == "local":
        validate_local_origin(values["origin"], port)
    elif not values["origin"].startswith("https://") or values["origin"].endswith("/"):
        raise SetupError(f"{path}: origin must be the page's https:// address without a trailing /")
    public_origin = str(values["public_origin"])
    if public_origin:
        validate_public_origin(path, public_origin, values["origin"], values["auth_mode"])
    if "{session}" not in values["attach"]:
        raise SetupError(f"{path}: attach must contain {{session}}, where the session's id goes")
    providers = values["providers"]
    if (not isinstance(providers, list) or not providers or any(p not in PROVIDERS for p in providers)
            or len(set(providers)) != len(providers)):
        raise SetupError(f"{path}: providers must be a non-empty list of {', '.join(PROVIDERS)}, each once")
    if values["default_provider"] not in providers:
        raise SetupError(f"{path}: default_provider must be enabled in providers")
    features = values["features"]
    if (not isinstance(features, list) or any(name not in FEATURES for name in features)
            or len(set(features)) != len(features)):
        raise SetupError(f"{path}: features must list optional features from {list(FEATURES)}, each once")
    last_use = values["last_use"]
    if (not isinstance(last_use, dict)
            or any("@" not in address or not isinstance(end, datetime) or end.tzinfo is None for address, end in last_use.items())):
        raise SetupError(f"{path}: last_use must give each address a time with its offset, such as "
                         '{"you@example.com" = 2030-01-15T10:00:00Z}')
    retired_accounts = values["retired_accounts"]
    others = {account.name for account in ACCOUNTS if not account.default}
    if not isinstance(retired_accounts, list) or any(not isinstance(name, str) or name not in others for name in retired_accounts):
        raise SetupError(f"{path}: retired_accounts must list Claude accounts other than the default one, such as"
                         f" {sorted(others)}")
    checked: dict[str, Any] = {**values, **paths, "timezone": timezone, "parts": part_tables, "providers": tuple(providers),
                               "features": tuple(features),
                               "offload": _read_offload(path, values["offload"]),
                               "hub": _read_hub(path, values["hub"]),
                               "flashcards": _read_flashcards(path, values["flashcards"]),
                               "retired_accounts": tuple(retired_accounts),
                               "last_use": {address: end.timestamp() for address, end in last_use.items()}}
    return Setup(**checked)


def _read_offload(path: Path, table: Any) -> Offload | None:
    """The [offload] table, checked; None when the setup has none."""
    if table is None:
        return None
    if (not isinstance(table, dict) or set(table) != {"host", "repos"} or not isinstance(table["host"], str)
            or not re.fullmatch(r"[A-Za-z0-9][\w.@-]*", table["host"]) or not isinstance(table["repos"], list)
            or not table["repos"] or any(not isinstance(repo, str) for repo in table["repos"])):
        raise SetupError(f"{path}: [offload] takes host, an SSH host name, and repos, a list of main checkouts")
    repos = tuple(Path(repo).expanduser() for repo in table["repos"])
    if any(not repo.is_absolute() for repo in repos):
        raise SetupError(f"{path}: [offload] repos must be absolute paths or start with ~/")
    return Offload(host=table["host"], repos=repos)


def _read_hub(path: Path, table: Any) -> HubSetup | None:
    """The [hub] table, checked; None when the setup has none."""
    if table is None:
        return None
    keys = {"url", "key_file", "sign_in", "restarts", "tunnel_state"}
    if not isinstance(table, dict) or not {"url", "key_file"} <= set(table) <= keys:
        raise SetupError(f"{path}: [hub] takes url and key_file, and optionally sign_in, restarts and tunnel_state")
    url = table["url"]
    url_error = (f"{path}: [hub].url must be the hub's http:// or https:// address without a path, a query, a "
                 "fragment or a trailing /")
    if not isinstance(url, str) or not re.fullmatch(r"https?://[^/?#\s]+", url):
        raise SetupError(url_error)
    try:
        address = urlsplit(url)
        _ = address.port
    except ValueError as exc:
        raise SetupError(url_error) from exc
    if not address.hostname:
        raise SetupError(url_error)
    given_key_file = table["key_file"]
    try:
        key_file = Path(given_key_file).expanduser() if isinstance(given_key_file, str) else None
    except RuntimeError:  # an unknown ~user
        key_file = None
    if key_file is None or not key_file.is_absolute():
        raise SetupError(f"{path}: [hub].key_file must be an absolute path or start with ~/")

    def command(name: str, value: Any) -> tuple[str, ...]:
        if not isinstance(value, list) or not value or any(not isinstance(word, str) or not word for word in value):
            raise SetupError(f"{path}: [hub] {name} must be a command as a list of words, such as [\"systemctl\", \"--user\", ...]")
        return tuple(value)

    def commands(name: str, allowed: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
        given = table.get(name, {})
        if not isinstance(given, dict) or any(key not in allowed for key in given):
            raise SetupError(f"{path}: [hub.{name}] takes a command for each of {', '.join(allowed)}")
        return {key: command(f"{name}.{key}", value) for key, value in given.items()}

    tunnel_state = table.get("tunnel_state")
    return HubSetup(url=url, key_file=key_file, sign_in=commands("sign_in", HUB_SIGN_INS),
                    restarts=commands("restarts", HUB_RESTARTS),
                    tunnel_state=None if tunnel_state is None else command("tunnel_state", tunnel_state))


def _read_flashcards(path: Path, table: Any) -> FlashcardsSetup | None:
    """The [flashcards] table, checked; None when the setup has none."""
    if table is None:
        return None
    if not isinstance(table, dict):
        raise SetupError(f"{path}: [flashcards] must be a table with cards, unlimited_decks and change_item")
    keys = {"cards", "unlimited_decks", "change_item"}
    if set(table) != keys:
        missing = ", ".join(sorted(keys - set(table))) or "none"
        unknown = ", ".join(sorted(set(table) - keys)) or "none"
        raise SetupError(f"{path}: [flashcards] takes cards, unlimited_decks and change_item (missing: {missing}; "
                         f"unknown: {unknown})")
    given_cards = table["cards"]
    try:
        cards = Path(given_cards).expanduser() if isinstance(given_cards, str) and given_cards else None
    except RuntimeError:  # an unknown ~user
        cards = None
    if cards is None or not cards.is_absolute():
        raise SetupError(f"{path}: [flashcards].cards must be an absolute path or start with ~/")
    decks = table["unlimited_decks"]
    if (not isinstance(decks, list) or any(not isinstance(deck, str) or not deck.strip() for deck in decks)
            or len(set(decks)) != len(decks)):
        raise SetupError(f"{path}: [flashcards].unlimited_decks must list deck names, each once, such as "
                         '["spanish"], or be []')
    change_item = table["change_item"]
    if not isinstance(change_item, str) or not change_item.strip():
        raise SetupError(f"{path}: [flashcards].change_item must be an item's key, such as \"todo-12\"")
    return FlashcardsSetup(cards=cards, unlimited_decks=frozenset(decks), change_item=change_item)


def validate_local_origin(origin: str, port: int) -> None:
    """Local mode is deliberately limited to the server's loopback HTTP address on `port`."""
    if origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
        raise SetupError(f"local origin must be http://127.0.0.1:{port} or http://localhost:{port}")


@functools.cache
def setup() -> Setup:
    """This install's setup, read once from SETUP_PATH."""
    return read_setup(SETUP_PATH, setup_tables())


def user_name() -> str:
    """What the page and the messages to sessions call the user."""
    return setup().name


def cockpit_skill_folder() -> Path:
    user = setup()
    return user.skills_repo / user.skills_folder / "cockpit"


def loopback_base(port: int) -> str:
    """The server's own address on this machine, listening on `port`."""
    return f"http://{LISTEN_HOST}:{port}"


def api_base() -> str:
    """Reach local mode under its configured Host; Google deployments use the loopback listener."""
    configured = setup()
    return configured.origin if configured.auth_mode == "local" else loopback_base(configured.port)


def instance_environment() -> dict[str, str]:
    """What a named instance's server puts in its own environment, so everything it starts belongs to it: the `cockpit`
    commands its sessions run reach it, and Codex runs on the instance's first Codex folder. That replaces a CODEX_HOME
    the shell set, which names another instance's folder or one Cockpit does not count. Nothing for the unnamed
    instance."""
    if not INSTANCE:
        return {}
    return {"COCKPIT_INSTANCE": INSTANCE, "CODEX_HOME": str(CODEX_HOMES[0])}


def private_data_dirs() -> None:
    """Create and tighten the two directories that hold private database files."""
    for path in (DATA_DIR, BACKUP_DIR):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
