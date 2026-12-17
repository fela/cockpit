"""What GitHub says about the pull requests Cockpit's items name.

`ask_merges` asks, in one query, whether each of an item's PRs merged and whether the user opened it, for an agent's
close of the item (SPEC CONTROL-15): a merge of the item's own PRs needs no finish step from the user. Cockpit asks
GitHub through the `gh` command, which is signed in as the user, so `viewerDidAuthor` says whether the user opened it.

`check_states` keeps the state of every pull request the open items link to, so the page draws each link to one as
open, draft, merged or closed (SPEC NEXT-66). It asks GitHub about them in one query per STATE_BATCH, every
CHECK_SECONDS, and stops asking about a PR once it merged.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic, time
from typing import Any

log = logging.getLogger(__name__)

CHECK_SECONDS = 60
TIMEOUT_SECONDS = 30
RETRY_AFTER = timedelta(hours=1)
STATE_BATCH = 50
RATE_LIMIT_DELAY = 60
RATE_LIMIT_MAX_DELAY = 3600
# How long GitHub stays down for the state poll before a failed poll is an error rather than a warning.
DOWN_ALERT = timedelta(minutes=10)
GH_SERVER_ERROR = re.compile(r"\AHTTP/[0-9.]+ 5[0-9]{2}(?: |\n|$)")
GH_THROTTLE_STATUS = re.compile(r"\AHTTP/[0-9.]+ (403|429)(?: |\n|$)")
GH_THROTTLE_MESSAGE = re.compile(r"\b(?:exceeded a secondary rate limit|API rate limit exceeded)\b", re.IGNORECASE)
GH_KEY = re.compile(r"^gh:([\w.-]+/[\w.-]+)#(\d+)$")
# A PR number has no leading zero, so it goes into a GraphQL query as written.
PULL_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d*)(?:[/?#]|$)")
MERGE_PART = (
    'p{index}: repository(owner: "{owner}", name: "{name}") {{ issueOrPullRequest(number: {number}) {{ __typename'
    " ... on PullRequest {{ merged viewerDidAuthor }} }} }}"
)
STATE_PART = (
    'p{index}: repository(owner: "{owner}", name: "{name}") {{ issueOrPullRequest(number: {number}) {{ __typename'
    " ... on PullRequest {{ state isDraft }} }} }}"
)


class GitHubError(Exception):
    """GitHub did not answer about an issue or PR."""


class GitHubDown(GitHubError):
    """GitHub answered a server error or nothing at all, on the first try and the retry."""


class GitHubRateLimit(GitHubError):
    def __init__(self, retry_after: float) -> None:
        super().__init__("GitHub rate-limited the pull request state check")
        self.retry_after = retry_after


@dataclass
class StateBackoff:
    """Pause polling across batches and newly added refs when GitHub throttles it; `down_since` is when GitHub
    began answering the poll with server errors or timeouts, None while it answers."""

    until: float = 0
    delay: int = RATE_LIMIT_DELAY
    down_since: datetime | None = None


def _rate_limit(headers: str, answer: Any, diagnostic: str) -> GitHubRateLimit | None:
    status = GH_THROTTLE_STATUS.match(headers)
    messages = [diagnostic]
    errors = []
    if isinstance(answer, dict):
        messages.append(str(answer.get("message", "")))
        entries = answer.get("errors")
        if isinstance(entries, list):
            errors = [error for error in entries if isinstance(error, dict)]
        messages.extend(str(error.get("message", "")) for error in errors)
    reported = any(error.get("type") == "RATE_LIMITED" for error in errors) or any(
        GH_THROTTLE_MESSAGE.search(message) for message in messages
    )
    if not status and not reported:
        return None
    values = {}
    for line in headers.splitlines()[1:]:
        name, _, value = line.partition(":")
        values[name.lower()] = value.strip()

    def seconds(name: str) -> int | None:
        value = values.get(name, "")
        return int(value) if value.isascii() and value.isdecimal() and len(value) <= 12 else None

    retry_after = seconds("retry-after")
    reset = seconds("x-ratelimit-reset") if values.get("x-ratelimit-remaining") == "0" else None
    reset_wait = reset - time() if reset is not None else 0
    if status and status[1] == "403" and retry_after is None and not reported and reset_wait <= 0:
        return None
    return GitHubRateLimit(max(retry_after or 0, reset_wait))


def url_ref(url: str) -> str | None:
    """The pull request `url` names, as `owner/repo#number`, or None when it names none."""
    match = PULL_URL.match(url)
    return f"{match[1]}#{match[2]}" if match else None


@dataclass(frozen=True)
class Merge:
    """Whether a ref is a pull request, whether it merged, and whether the user opened it; all False for an issue."""

    pull: bool
    merged: bool
    mine: bool


def ask_merges(refs: list[str]) -> dict[str, Merge]:
    """Whether each pull request in `refs` merged, from one GitHub query. It fails unless GitHub answers about every
    one of them."""
    parts = []
    for index, ref in enumerate(refs):
        repo, number = ref.split("#")
        owner, name = repo.split("/")
        parts.append(MERGE_PART.format(index=index, owner=owner, name=name, number=int(number)))
    try:
        result = subprocess.run(
            ["gh", "api", "graphql", "-f", "query={ " + " ".join(parts) + " }", "--jq", ".data"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHubError(f"gh took over {TIMEOUT_SECONDS} s") from exc
    except OSError as exc:
        raise GitHubError(f"gh did not start: {exc}") from exc
    if result.returncode != 0:
        raise GitHubError(" ".join(result.stderr.split()) or f"gh exited with {result.returncode}")
    try:
        answer = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubError(f"gh answered no JSON: {result.stdout[:200]!r}") from exc
    merges = {}
    for index, ref in enumerate(refs):
        part = answer.get(f"p{index}") if isinstance(answer, dict) else None
        number = part.get("issueOrPullRequest") if isinstance(part, dict) else None
        if not isinstance(number, dict):
            raise GitHubError(f"GitHub knows no issue or pull request {ref}")
        merges[ref] = Merge(
            pull=number["__typename"] == "PullRequest",
            merged=bool(number.get("merged")),
            mine=bool(number.get("viewerDidAuthor")),
        )
    return merges


@dataclass(frozen=True)
class States:
    """GitHub's answer about some pull requests: the state of each it knows (`found`), and why it gave none for
    the others (`missing`)."""

    found: dict[str, str]
    missing: dict[str, str]


def _state(answer: dict[str, Any]) -> str:
    if answer["state"] == "MERGED":
        return "merged"
    if answer["state"] == "CLOSED":
        return "closed"
    return "draft" if answer["isDraft"] else "open"


def ask_states(refs: list[str]) -> States:
    """The state of each pull request in `refs`, from one GitHub query. GitHub answers the PRs it can and names
    the others in its errors, with gh exiting nonzero, so the answer is read whatever gh's exit code."""
    parts = []
    for index, ref in enumerate(refs):
        repo, number = ref.split("#")
        owner, name = repo.split("/")
        parts.append(STATE_PART.format(index=index, owner=owner, name=name, number=number))
    args = ["gh", "api", "graphql", "--include", "-f", "query={ " + " ".join(parts) + " }"]
    timed_out = False
    for attempt in range(2):
        try:
            result = subprocess.run(
                args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if attempt:
                when = "twice" if timed_out else "on the retry"
                raise GitHubDown(f"gh took over {TIMEOUT_SECONDS} s {when}") from exc
            timed_out = True
            continue
        except OSError as exc:
            raise GitHubError(f"gh did not start: {exc}") from exc
        # gh --include prints the HTTP status and headers before the response body.
        headers, _, body = result.stdout.partition("\n\n") if result.stdout.startswith("HTTP/") else ("", "", result.stdout)
        answer = None
        decode_error = None
        try:
            answer = json.loads(body)
        except json.JSONDecodeError as exc:
            decode_error = exc
        if (limited := _rate_limit(headers, answer, result.stderr or "")) is not None:
            raise limited
        if isinstance(answer, dict) and isinstance(answer.get("data"), dict):
            break
        server_error = GH_SERVER_ERROR.match(result.stdout)
        if not attempt and server_error:
            continue
        missing = "JSON" if decode_error else "data"
        message = " ".join(result.stderr.split()) or f"gh answered no {missing}: {body[:200]!r}"
        raise (GitHubDown if server_error else GitHubError)(message) from decode_error
    errors = {
        error["path"][0]: error.get("message", "")
        for error in answer.get("errors", []) if isinstance(error, dict) and error.get("path")
    }
    found: dict[str, str] = {}
    missing: dict[str, str] = {}
    for index, ref in enumerate(refs):
        part = answer["data"].get(f"p{index}")
        number = part["issueOrPullRequest"] if isinstance(part, dict) else None
        if isinstance(number, dict) and number["__typename"] == "PullRequest":
            found[ref] = _state(number)
        elif isinstance(number, dict):
            missing[ref] = "it is an issue"
        else:
            missing[ref] = errors.get(f"p{index}") or "GitHub knows no such pull request"
    return States(found=found, missing=missing)


def check_states(
    conn: sqlite3.Connection, ask: Callable[[list[str]], States], refs: list[str], failed: dict[str, datetime],
    now: datetime, backoff: StateBackoff,
) -> list[str]:
    """Ask GitHub the state of each pull request in `refs` that has not merged, and keep the answers; returns the
    refs whose state changed.

    `failed` holds when each lookup last failed, so a broken one is asked again only after RETRY_AFTER.
    `backoff` holds GitHub's cooldown for the whole state poll. A batch GitHub is down for is asked again next
    time, with a warning until some batch has been down at every poll for DOWN_ALERT.
    """
    if monotonic() < backoff.until:
        return []
    known = {record["ref"]: record["state"] for record in conn.execute("SELECT ref, state FROM pull_states")}
    asking = [
        ref for ref in refs
        if known.get(ref) != "merged" and not (ref in failed and now - failed[ref] < RETRY_AFTER)
    ]
    changed = []
    answered = False
    down: GitHubDown | None = None
    for start in range(0, len(asking), STATE_BATCH):
        batch = asking[start:start + STATE_BATCH]
        try:
            answer = ask(batch)
        except GitHubRateLimit as exc:
            wait = max(backoff.delay, exc.retry_after)
            backoff.until = monotonic() + wait
            backoff.delay = min(backoff.delay * 2, RATE_LIMIT_MAX_DELAY)
            log.warning("GitHub rate-limited pull request state checks; retrying after %.0f s", wait)
            _note_outage(backoff, down, answered, now)
            return changed
        except GitHubDown as exc:
            down = exc
            continue
        except GitHubError as exc:
            for ref in batch:
                failed[ref] = now
            log.error("asking GitHub the state of %s failed: %s", ", ".join(batch), exc)
            continue
        answered = True
        for ref, reason in answer.missing.items():
            failed[ref] = now
            log.error("asking GitHub the state of %s failed: %s", ref, reason)
        for ref, state in answer.found.items():
            failed.pop(ref, None)
            conn.execute(
                "INSERT INTO pull_states (ref, state, checked_at) VALUES (?, ?, ?)"
                " ON CONFLICT (ref) DO UPDATE SET state = excluded.state, checked_at = excluded.checked_at",
                (ref, state, now.strftime("%Y-%m-%dT%H:%M:%SZ")),
            )
            if known.get(ref) != state:
                changed.append(ref)
    if answered:
        backoff.delay = RATE_LIMIT_DELAY
    _note_outage(backoff, down, answered, now)
    return changed


def _note_outage(backoff: StateBackoff, down: GitHubDown | None, answered: bool, now: datetime) -> None:
    """Ends GitHub's outage on a poll where a batch answered and none was down. Logs a poll where a batch was down:
    as a warning until some batch has been down at every poll for DOWN_ALERT, otherwise as an error."""
    if down is None:
        if answered:
            backoff.down_since = None
        return
    if backoff.down_since is None:
        backoff.down_since = now
    if now - backoff.down_since < DOWN_ALERT:
        log.warning("asking GitHub the state of pull requests failed: %s; an error follows when it stays down for %d"
                    " minutes", down, DOWN_ALERT // timedelta(minutes=1))
    else:
        log.error("asking GitHub the state of pull requests failed for %d minutes: %s",
                  (now - backoff.down_since) // timedelta(minutes=1), down)


def pull_states(conn: sqlite3.Connection) -> dict[str, str]:
    """Each known pull request's state by its ref, as `state.pull_states` shows it."""
    return {record["ref"]: record["state"] for record in conn.execute("SELECT ref, state FROM pull_states")}
