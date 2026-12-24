"""Deliver a message from Cockpit to a Claude Code session.

A live session (its process runs) gets the text over its messaging socket: an
idle session starts a turn, a busy one reads it between tool calls. A stopped
session is resumed in the background with the text as its prompt. A new
session is started in the background in the chosen checkout, on Opus 5.6 at
NEW_SESSION_EFFORT. A session whose options say RETIRED_EFFORT moves to
NEW_SESSION_EFFORT before Cockpit gives it a turn, once nothing runs in it
(Deliverer._lower_effort).

A message the user wrote reaches a live session as the user's own prompt (SPEC MSG-3):
Claude Code treats a socket message as another session's words, so Cockpit
waits until the session's turn is over, stops it and resumes it with the text.
While the turn runs the message waits, queued with `waits_since` set; the
server's wake loop sends it once the turn is over. All of the user's messages
that wait for one session go together, oldest first, in one prompt (SPEC
MSG-7), so each new message adds no turn and no wait of its own. A session
whose turn ended while a background command or a scheduled prompt it started
runs on gets them at once as well: the stop ends that work, and the message
says so. Only a turn under way, or a background subagent, which would lose its
work, makes them wait, and once the oldest has waited WAIT_LIMIT Cockpit stops
the session and they go. Agents' messages and Cockpit's own go over the socket,
except Cockpit's archive message (SPEC SESSION-4), which waits like the user's,
so the session reads it before Cockpit stops it.

Every `claude` Cockpit runs for a session runs on the Claude account the session started on
(Session.account, SPEC SESSION-17): its resume, its stop, its effort change. A new session goes to
the account the picker names (accounts.pick), and checkouts are marked trusted in that account's state.

A message the user hands a step off with waits first for Take back (SPEC MSG-8): it
stays queued with `take_back_until` set, which no delivery claims, until the
page's notice with Take back is gone, so Take back stops it for certain.

Cockpit never sends a message twice on its own. A failure before anything reached
Claude is recorded as failed with the reason. A failure after Claude may have
the text (a socket write that broke off, a `claude --bg` that timed out, a
resume whose process or prompt never showed) is recorded as failed with "Delivery
uncertain", so the user checks the session before pressing Retry. Errors after the
text certainly arrived (looking up a new session's UUID) leave the message sent
and say what is missing; the item left unlinked shows as a warning on the page
and in `cockpit get`, and no longer waits for the sweeper, so no second session
starts for it. Cockpit cannot stop another process from starting the
same session between its lookup and the resume; deliveries Cockpit itself makes
to one session are serialized by a per-session lock and look the session up
again inside it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cockpit import accounts, config, db, handovers, limits, moves, parts, patterns, rank, removals, store, wakes
from cockpit.acp_agent import Agents, StillWorking
from cockpit.codex_agent import CodexAgent, CodexError
from cockpit.codex_worker import WorkerClient
from cockpit.config import Account, user_name
from cockpit.sessions import (
    COCKPIT_BATCH_SEPARATOR,
    IN_FLIGHT_WORDS,
    LookupFailed,
    Session,
    claude_command,
    has_conversation,
    last_model,
    local_command_ran_since,
    prefixed,
    received,
    turn_ended,
)
from cockpit.store import (
    ARCHIVE_PENDING,
    SWEEP_SESSION_NAMES,
    WORKING_LIMIT,
    Conflict,
    Invalid,
    NotFound,
    chosen_effort,
    close_refusal,
    create_message,
    defused,
    end_archive,
    from_ask,
    stop_refusal,
    working_sessions,
)

log = logging.getLogger(__name__)

SOCKET_TIMEOUT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 60
# After a resume the session's process shows up in the listing, and then its
# prompt in its transcript. The lock is held until both have, so a second message
# finds the new turn under way: before the process shows, it would resume again
# (which starts a copy), and before the prompt shows, the transcript still ends
# with the last turn's end, so it would stop the session before Claude wrote the
# first prompt, which is then lost. On a loaded host a `claude agents` listing can
# run to its timeout and a resumed session shows late, so the wait covers several
# listings; a prompt has shown up to 95 s after its resume.
RESUME_SETTLE_SECONDS = 180
# A stopped process leaves the listing's pid empty within seconds; a restart
# resumes the session only after that, or Claude would start a copy.
STOP_SETTLE_SECONDS = 30
# Claude's daemon can still count a stopped session as running a moment after the
# listing shows no process, and a resume then starts a copy; the resume waits this long.
STOP_GRACE_SECONDS = 5
# When Cockpit stops, such as for a deploy's restart, it waits this long at most for the deliveries under way, so a
# Run's result or an agent's message is not cut off mid-send (SPEC MSG-5). Below systemd's 90 s stop timeout. A
# resume's wait for its prompt can outlast it on a loaded host; Claude has the message by then, the restart marks
# it uncertain (mark_interrupted), and store.confirm_uncertain finds it in the session's transcript.
DRAIN_SECONDS = 75
RESUME_POLL_SECONDS = 1.0
# A new session can take a moment to appear in `claude agents`; Cockpit looks for
# it this long. A session not found by
# then is not linked to its item; the item shows as a warning instead
# (store.unlinked_warnings).
NEW_SESSION_LOOKUP_SECONDS = 30
NEW_SESSION_LOOKUP_PAUSE_SECONDS = 2.0
# A session Cockpit starts does the work and checks that it works before it calls a step ready, so it runs the
# strongest model, at high effort.
NEW_SESSION_MODEL = config.MAIN_MODEL
NEW_SESSION_EFFORT = "high"
# A background session keeps the options it started with. A resume cannot pass --effort (Claude then starts a copy), so
# Cockpit resumes the session with the command `/effort NEW_SESSION_EFFORT`, which Claude Code runs without calling the
# model and keeps in the session's options. Change the two together.
RETIRED_EFFORT = "xhigh"
# A typed `/effort` or `/model` also saves its value as the user's default for new sessions, in the account's
# settings.json; Claude Code has no typed form that changes only the session. Cockpit puts that default back after each
# command it types (kept_defaults), so the user's defaults change only when the user changes them.
# A command that has not run when Cockpit stops waiting, for example behind a startup dialog, saves later; Cockpit
# watches the session's transcript this long for it and puts the default back once it has run.
LATE_COMMAND_LIMIT = timedelta(hours=24)
LATE_COMMAND_POLL_SECONDS = 10.0
# How long after `/model`'s output Cockpit waits for Claude's save of it to land (_model_saved).
MODEL_SAVE_SECONDS = 30.0
WAIT_LIMIT = timedelta(minutes=15)
# How long Cockpit waits for a session's turn on its archive message to end before it leaves the
# session running (SPEC SESSION-4).
ARCHIVE_WAIT_LIMIT = timedelta(hours=1)
# Cockpit stops a live background session whose turn is over, with nothing running or waiting in it (stop_refusal; an
# open step to it needs no process, since the user's answer resumes it), once it has been idle IDLE_STOP_AFTER (SPEC
# SESSION-15). Claude keeps its conversation, and the prompt cache is gone after an hour either way, so the stop costs
# no tokens; it frees process memory, and the next message resumes it on the current Claude Code.
IDLE_STOP_AFTER = timedelta(hours=1)
# While less than LOW_MEMORY_SHARE of the machine's memory is available, an idle session stops after
# IDLE_STOP_AFTER_LOW_MEMORY instead. A session resumed within the hour may then write its prompt cache again; that
# costs less than work the kernel kills.
LOW_MEMORY_SHARE = 0.3
IDLE_STOP_AFTER_LOW_MEMORY = timedelta(minutes=15)
# Claude can call a turn over while its job file still lists background work (Session.in_flight), such as a review
# the session waits on. An idle stop would end that work with nobody to take its result, so such a session keeps
# running, at any memory level, until it has been idle BACKGROUND_WORK_LIMIT; work listed that long counts as stuck.
BACKGROUND_WORK_LIMIT = timedelta(hours=6)
# A delivery that started a session's work holds its place this long after it ends, or until the listing shows the
# session at work: a resumed or new session takes a moment to show as working.
PLACE_SECONDS = 120
# Told to a session Cockpit stopped before its turn was over, after the user's message.
CUT_SHORT = (
    "Cockpit stopped this session before your turn was over, to give you this message. Your background commands,"
    " subagents and scheduled prompts have ended. After handling the message, start again the ones you still need."
)
# Told to a session Cockpit stopped after its turn was over while background work it started ran on.
AFTER_TURN = (
    "Cockpit stopped this session after your turn was over, to give you this message. Your background commands,"
    " subagents and scheduled prompts have ended. Start again the ones you still need."
)
# Added to a delivery's detail when Cockpit moved the session off RETIRED_EFFORT first.
LOWERED = f"; first moved it from {RETIRED_EFFORT} to {NEW_SESSION_EFFORT} effort"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_BACKGROUNDED = re.compile(r"backgrounded · (\S+)")
# Claude's own notes when a resume started a copy instead.
_COPY = re.compile(r"started a (?:restricted )?copy(?: of that conversation)? as ([\w-]+)")
# How `claude rm` fails while Claude's background service restarts. It is no refusal: the next poll asks again.
_SERVICE_RESTARTING = "the background service may be restarting"

Runner = Callable[[Account, list[str], Path], subprocess.CompletedProcess[str]]
Trust = Callable[[Account, Path], None]
Lookup = Callable[[str], Session | None]
ShortIdLookup = Callable[[Account, str], str | None]
# The account a new session goes to, and why in words (accounts.pick).
Pick = Callable[[], tuple[Account, str]]
# Every session of every provider, as the page lists them; may be a few seconds old.
Listed = Callable[[], list[Session]]


class DeliveryError(Exception):
    """The message did not reach the session, or may have; the text says which and why."""


class ListingFailed(DeliveryError):
    """Listing Claude's sessions failed, so Cockpit cannot tell which account's copy runs; trying later may work."""


class Waiting(Exception):
    """The user's message waits for the live session's turn to end; nothing was sent (SPEC MSG-3)."""


class AtCapacity(Exception):
    """WORKING_LIMIT sessions work already, so the message waits for a place; nothing was sent (SPEC SESSION-23)."""


class SessionGone(Exception):
    """The Claude session a message on a task goes to is gone from this machine; a new session takes the task over
    (SPEC MSG-20). Nothing was sent."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.session_id = session_id


def uncertain(what: str) -> DeliveryError:
    return DeliveryError(f"Delivery uncertain: {what}. Check the session before retrying.")


def run_command(account: Account, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # Large prompts travel on stdin so each command argument stays within the operating system's limit.
    prompt = None
    if "--bg" in args and len(args[-1].encode("utf-8")) > 64 * 1024:
        prompt, args = args[-1], args[:-1]
    return subprocess.run(
        claude_command(account, args), cwd=cwd, capture_output=True, text=True, input=prompt,
        timeout=COMMAND_TIMEOUT_SECONDS, check=False,
    )


def reply_line(message: dict[str, Any]) -> str:
    """How to answer an agent's message (SPEC MSG-5): Claude Code's SendMessage only reaches sessions on its own
    account, and the sender's --as name is no session name, so the receiver gets the command that reaches it."""
    about = f" --item {message['item_id']}" if message["item_id"] is not None else ""
    return (f"To reply, run `cockpit send --session {message['from_session']}{about} --as <your name>` with your reply"
            " on stdin. SendMessage does not reach it.")


def compose(conn: Any, message: dict[str, Any]) -> str:
    """The delivered text: the sender line, the message, and the step it answers.

    A new session knows nothing about the item, so it also gets the step's body and links; a new
    session for an item without a step (a to-do the user added, SPEC CONTROL-8) gets the item's place.
    The context carries agents' words (the step's ask and body, the item's title and links), so a line in
    it that looks like a sender header is marked (`defused`): it cannot pass for the user's or Cockpit's.
    """
    text = prefixed(message["author"], message["text"])
    if message.get("handover_context"):
        text += "\n\n---\nCockpit context: agent transfer\n" + message["handover_context"]
    # Who attached images or files: the user, or an agent sending from its own session.
    sender = user_name() if message["author"] == "user" else "The sender"
    if message["images"]:
        # The images sent with the words (SPEC MSG-18), on the message's task.
        ids = ", ".join(map(str, message["images"]))
        text += (f"\n\n{sender} sent {'this image' if len(message['images']) == 1 else 'these images'} with the"
                 f" message: {ids}. Save each with `cockpit image get ID --out FILE`, then open the file to see it.")
    if message["files"]:
        # The files of any kind sent with the words (SPEC MSG-18), on disk where the session reads them.
        files = store.message_files(conn, message)
        text += (f"\n\n{sender} sent {'this file' if len(files) == 1 else 'these files'} with the message: "
                 + "; ".join(file_line(each) for each in files) + ".")
    if message["from_session"] is not None:
        text += "\n\n" + reply_line(message)
    # A message that starts a session (`new_cwd`) is its first prompt until delivered, also on a retry after
    # Codex created the thread but failed to start its first turn (the thread is then its `session_id`).
    first = message["session_id"] is None or message["new_cwd"] is not None
    gone = handovers.gone_source(conn, message) if first else None
    if message["step_id"] is None:
        if first and message["item_id"] is not None:
            lines = _new_item_session(conn, message["item_id"])
            if gone is not None:
                lines += ["", *_taking_over(conn, gone, message["item_id"])]
            if message["fork_of"] is not None:
                lines += _forked(message)
            return text + "\n" + defused("\n".join(lines))
        return text
    step = db.row(conn.execute("SELECT * FROM steps WHERE id = ?", (message["step_id"],)).fetchone())
    if step is None:
        return text
    item = db.row(conn.execute("SELECT key, title, links, fire_and_forget FROM items WHERE id = ?", (step["item_id"],)).fetchone())
    handed = step["handoff_message_id"] == message["id"]
    # A later message to the session that holds the step, such as the output of a command the user ran from it,
    # leaves the step with that session.
    holder = (
        conn.execute("SELECT session_id FROM messages WHERE id = ?", (step["handoff_message_id"],)).fetchone()
        if step["handoff_message_id"] is not None and not handed
        else None
    )
    held = holder is not None and message["session_id"] is not None and holder[0] == message["session_id"]
    relation = f"{user_name()} hands you" if handed else "this answers"
    lines = [
        "",
        "---",
        f"Cockpit context: {relation} step {step['id']}.",
        f"Item {step['item_id']}: {item['title']}",  # ty: ignore[not-subscriptable]
        f"Key: {item['key']}",  # ty: ignore[not-subscriptable]
        f"The step asked: {message['step_ask']}",
    ]
    if step["ask"] != message["step_ask"]:
        lines.append(f"The step has changed since; it now asks: {step['ask']}")
    if message["answer_pick"] is not None:
        lines.append(_picked(message["answer_pick"]))
    if first:
        if gone is not None:
            lines += ["", *_taking_over(conn, gone, step["item_id"])]
        if step["body"].strip():
            lines += ["", step["body"]]
        if item["links"]:  # ty: ignore[not-subscriptable]
            lines += ["", "Links: " + ", ".join(f"[{link['label']}]({link['url']})" for link in item["links"])]  # ty: ignore[not-subscriptable]
        # A new session on a fire-and-forget to-do (SPEC CONTROL-24), such as one started from its blocker step,
        # works the same way as the first.
        if item["fire_and_forget"] and not message["completes"]:  # ty: ignore[not-subscriptable]
            lines += ["", *_fire_and_forget(step["item_id"])]
    if message["completes"]:
        # A closing answer or a last message sent with Task done (SPEC CONTROL-15): the user's press completed the
        # item, so its steps are closed already.
        lines += [
            "",
            f"{user_name()} completed this item with that message. Cockpit closed its steps and moved it to stage done.",
            (
                "Do what the message says in this turn. Then commit and push only as the task allows, and end"
                f" without a question for {user_name()}."
            ),
            "Cockpit archives this session after the turn, unless the session has other open steps.",
            (
                "If the last part fails or work is left after all, put that work on a new item that links this one,"
                f" item {step['item_id']}. This item stays done. Put a step there if {user_name()} has to act on it."
            ),
        ]
    elif handed or held:
        lines += [
            "",
            (
                f"The step is out of {user_name()}'s queue until you have dealt with it."
                if handed
                else f"{user_name()} handed you this step earlier. You still hold it, and it stays out of their queue"
                " until you have dealt with it."
            ),
        ]
        if rank.finishing(step):
            lines += [
                f"This is the item's finish step: only {user_name()} closes the task.",
                (
                    "First do everything the message asks. Then put the item's summary as where it stands now, and"
                    f' return the step with your reply: `cockpit step return {step["id"]} --as <your name> --note'
                    ' "<your reply>"`.'
                ),
                (
                    "If you rewrote the step since the hand-off, Cockpit keeps that card and puts your note at the"
                    " top of its body. Otherwise Cockpit rewrites the step around your reply: its ask becomes your"
                    f" reply's first sentence, below it come {user_name()}'s message and your reply, then where the"
                    " task stands, and old answers go."
                ),
                (
                    "Keep the step while part of what the message asks is still pending, such as a PR to ship, a"
                    " review or a reply: put the item's waiting_on (if you rewrite the step's ask while waiting,"
                    " rewrite it again to the finished card before returning it)."
                ),
            ]
        else:
            lines += [
                f"When nothing is left for {user_name()}, close it: `cockpit step done {step['id']} --as <your name>`.",
                (
                    f"When {user_name()} asked a question or still has to decide something, rewrite the step with"
                    " `cockpit step put` on the same item and need. Its first lines answer each question plainly."
                    f" Its ask is what {user_name()} decides now. Then return it to their queue:"
                    f" `cockpit step return {step['id']} --as <your name>`."
                ),
            ]
            if message["author"] == "user":
                lines.append(
                    f"Before you put a rewrite, check it against {user_name()}'s message and the step as"
                    f" {user_name()} saw it. Make sure the revised step answers the message and explains the next action."
                )
    elif step["status"] != "open":
        lines += ["", f"The step is {step['status']} now."]
    elif message["hands_off"] or step["handoff_message_id"] is not None:
        lines += [
            "",
            (
                f"This message no longer hands you the step. It went back to {user_name()}, or a later message holds"
                " it now. Leave the step as it is."
            ),
        ]
    else:
        lines += [
            "",
            f"When the message settles that step, act on it, then close it: `cockpit step done {step['id']} --as <your name>`.",
        ]
    return text + "\n" + defused("\n".join(lines))


def _picked(pick: dict[str, Any]) -> str:
    """What a message whose words are one of the step's offered answers says about how the user chose it (SPEC
    MSG-21): which answer, among which answers, after how long on the card by the step's timer. Words a follow-up
    joins to the message stay the user's own."""
    number = pick["number"]
    offered = "; ".join(f'{n} "{text}"' for n, text in enumerate(pick["offered"], 1))
    seconds = pick["seconds"]
    spent = (
        "with no time on the step's timer" if seconds == 0
        else "after 1 second on the card by the step's timer" if seconds == 1
        else f"after {seconds} seconds on the card by the step's timer" if seconds < 120
        else f"after {round(seconds / 60)} minutes on the card by the step's timer"
    )
    return (
        f'{user_name()}\'s reply "{pick["offered"][number - 1]}" is, word for word, answer {number} of the'
        f" {len(pick['offered'])} the step offered ({offered}), so most likely a pressed answer button, sent {spent}."
        f" Weigh that reply as a quick pick among your options, weaker than words {user_name()} came up with; any"
        f" other words in this message are {user_name()}'s own."
    )


class SocketUnreachable(OSError):
    """The connection failed, so nothing was written."""


def write_to_socket(path: Path, text: str) -> None:
    line = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(SOCKET_TIMEOUT_SECONDS)
        try:
            connection.connect(str(path))
        except OSError as exc:
            raise SocketUnreachable(str(exc)) from exc
        connection.sendall(line.encode())


# The entry Claude Code itself writes for a folder whose trust prompt was accepted.
TRUSTED_PROJECT = {
    "allowedTools": [],
    "mcpContextUris": [],
    "mcpServers": {},
    "enabledMcpjsonServers": [],
    "disabledMcpjsonServers": [],
    "hasTrustDialogAccepted": True,
    "hasClaudeMdExternalIncludesApproved": False,
    "hasClaudeMdExternalIncludesWarningShown": False,
}
# Deliveries to different sessions run at once; each trust is a read, a change and a replace of the account's state.
TRUST_LOCK = threading.Lock()


def trust_checkout(checkouts_dir: Path, claude_state: Path, cwd: Path) -> None:
    """Mark the checkout that holds `cwd` trusted in Claude Code's state, before a `claude --bg` there.

    `claude --bg` refuses ("Workspace not trusted") in a git checkout without a trusted entry of its own:
    Claude Code looks for trust from the start folder up to the nearest git checkout and in the main
    checkout of a worktree, never above a checkout. So a checkout (the folder with a `.git` nearest above
    `cwd` inside the checkouts directory, at any depth, as a project's own checkout may be) gets an entry
    when it has none, and its entry set trusted when it says untrusted. A folder there inside no git
    checkout, and the checkouts directory itself, take the directory's trust, which is recorded separately in
    each account's state. A directory outside the checkouts folder stays unchanged."""
    try:
        parts = cwd.resolve().relative_to(checkouts_dir.resolve()).parts
    except ValueError:
        return
    folders = [checkouts_dir.joinpath(*parts[:depth]) for depth in range(len(parts), 0, -1)]
    checkout = str(next((folder for folder in folders if (folder / ".git").exists()), checkouts_dir))
    with TRUST_LOCK:
        state = json.loads(claude_state.read_text())
        projects = state.setdefault("projects", {})
        project = projects.get(checkout)
        if project is None:
            projects[checkout] = dict(TRUSTED_PROJECT)
        elif project.get("hasTrustDialogAccepted"):
            return
        else:
            project["hasTrustDialogAccepted"] = True
        _replace_json(claude_state, state)
    log.warning("marked %s trusted in %s so claude --bg can start there", checkout, claude_state)


def _replace_json(path: Path, data: dict[str, Any]) -> None:
    """Write `data` to the existing file `path`, keeping its mode. Claude Code rewrites its files often; replacing the
    file whole keeps any reader from seeing half of it."""
    descriptor, name = tempfile.mkstemp(prefix=f"{path.name}.cockpit-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(json.dumps(data, indent=2))
            os.fchmod(handle.fileno(), path.stat().st_mode & 0o777)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


# Cockpit's commands for different sessions run at once, and the accounts share one settings.json.
SETTINGS_LOCK = threading.Lock()


def _settings(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


Leaf = tuple[str, ...]


def _default_leaves(settings: dict[str, Any], key: str) -> dict[Leaf, Any]:
    """The settings a typed `/model` or `/effort` (`key`) saves, by their path in settings.json; an absent one is None."""
    if key == "model":
        return {("model",): settings.get("model")}
    leaves: dict[Leaf, Any] = {("effortLevel",): settings.get("effortLevel")}
    models = settings.get("modelSettings")
    for model, options in (models if isinstance(models, dict) else {}).items():
        if isinstance(options, dict):
            leaves[("modelSettings", model, "effortLevel")] = options.get("effortLevel")
    return leaves


def _node(settings: dict[str, Any], path: Leaf) -> Any:
    for part in path:
        settings = settings.get(part) if isinstance(settings, dict) else None
    return settings


def _set_leaf(settings: dict[str, Any], before: dict[str, Any], leaf: Leaf, value: Any) -> None:
    """Set `leaf` to `value`, or remove it for None along with the objects holding it that `before` did not have."""
    parent = _node(settings, leaf[:-1])
    if value is not None:
        parent[leaf[-1]] = value
        return
    del parent[leaf[-1]]
    for depth in range(len(leaf) - 1, 0, -1):
        if _node(settings, leaf[:depth]) == {} and _node(before, leaf[:depth]) is None:
            del _node(settings, leaf[: depth - 1])[leaf[depth - 1]]


@dataclass(frozen=True)
class SavedDefaults:
    """The account settings as they were before Cockpit typed `/{key} {value}`."""

    key: str
    value: str
    before: dict[Path, dict[str, Any]]

    @property
    def command(self) -> str:
        return f"/{self.key} {self.value}"


def _put_back(saved: SavedDefaults) -> None:
    """Put back each default that now holds the value of Cockpit's command and held another before it. A default
    that changed to some other value meanwhile was changed by someone else, so it stays, with an error to look at.
    The caller holds SETTINGS_LOCK."""
    for path, before in saved.before.items():
        current = _settings(path)
        old = _default_leaves(before, saved.key)
        changed = {leaf: value for leaf, value in _default_leaves(current, saved.key).items() if value != old.get(leaf)}
        put_back = [leaf for leaf, value in changed.items() if value == saved.value]
        for leaf in changed.keys() - put_back:
            log.error(
                "left %s in %s at %r: it changed from %r while Cockpit ran %s, to a value other than Cockpit's",
                ".".join(leaf), path, changed[leaf], old.get(leaf), saved.command,
            )
        if not put_back:
            continue
        for leaf in put_back:
            _set_leaf(current, before, leaf, old.get(leaf))
        _replace_json(path, current)
        log.info(
            "put back the user's default %s in %s after Cockpit's %s",
            ", ".join(".".join(leaf) for leaf in put_back), path, saved.command,
        )


@contextmanager
def kept_defaults(key: str, value: str) -> Iterator[SavedDefaults]:
    """Run the body, which types `/{key} {value}` into a session and waits until Claude has run it, then put back the
    user's default that the command saved in each account's settings.json (_put_back)."""
    paths = list(dict.fromkeys((account.folder / "settings.json").resolve() for account in config.ACCOUNTS))
    with SETTINGS_LOCK:
        saved = SavedDefaults(key, value, {path: _settings(path) for path in paths})
        try:
            yield saved
        finally:
            _put_back(saved)


@contextmanager
def allowed_switch(path: Path, session_id: str, model: str) -> Iterator[None]:
    """While the body runs, let Claude switch `session_id` to `model` without asking. Claude Code asks the user to
    confirm a `/model` that makes it re-read a cached conversation, and a background session
    waits on that question with no one there to answer it. A PreModelSwitch hook in the session's account's settings
    file `path` allows that one switch (cli.allow_model_switch). Run inside kept_defaults, which holds SETTINGS_LOCK.
    A second account's settings file can be a link to the first's (scripts/second-account.sh), so Cockpit writes the
    file the link points to and keeps the link."""
    path = path.resolve()
    expires_at = int(time.time()) + 2 * COMMAND_TIMEOUT_SECONDS
    command = shlex.join(["cockpit", "allow-model-switch", session_id, model, "--expires-at", str(expires_at)])
    entry = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
    if not path.exists():
        path.write_text("{}")
    settings = _settings(path)
    settings.setdefault("hooks", {}).setdefault("PreModelSwitch", []).append(entry)
    _replace_json(path, settings)
    try:
        yield
    finally:
        settings = _settings(path)
        hooks = settings.get("hooks", {})
        if entry in hooks.get("PreModelSwitch", []):
            hooks["PreModelSwitch"].remove(entry)
            if not hooks["PreModelSwitch"]:
                del hooks["PreModelSwitch"]
            if not hooks:
                del settings["hooks"]
            _replace_json(path, settings)
        else:
            log.error("Cockpit's PreModelSwitch hook for session %s left %s before Cockpit removed it", session_id, path)


def _model_saved(saved: SavedDefaults) -> bool:
    """Whether Claude has saved the value of Cockpit's command as the default. Claude saves `/effort` before it shows
    the command's output; it shows `/model`'s output after waiting at most 3 s for the save (Claude Code 2.1.325),
    which can land later. An account whose default already held the value has nothing to save."""
    if saved.key != "model":
        return True
    waiting = [path for path, before in saved.before.items() if before.get("model") != saved.value]
    return not waiting or any(_settings(path).get("model") == saved.value for path in waiting)


def _wait_for_save(saved: SavedDefaults) -> None:
    """Wait up to MODEL_SAVE_SECONDS after the command's output for Claude to save its value (_model_saved)."""
    deadline = time.monotonic() + MODEL_SAVE_SECONDS
    while not _model_saved(saved):
        if time.monotonic() >= deadline:
            log.error(
                "Claude did not save %s as the user's default within %s s of showing its output; if it saves it"
                " later, the user's default changes",
                saved.command, MODEL_SAVE_SECONDS,
            )
            return
        time.sleep(RESUME_POLL_SECONDS)


def _put_back_when_ran(session_id: str, started_ms: int, saved: SavedDefaults) -> None:
    """Wait up to LATE_COMMAND_LIMIT for the session to run Cockpit's command, then put back what it saved."""
    deadline = time.monotonic() + LATE_COMMAND_LIMIT.total_seconds()
    while time.monotonic() < deadline:
        if local_command_ran_since(session_id, started_ms):
            _wait_for_save(saved)
            with SETTINGS_LOCK:
                _put_back(saved)
            return
        time.sleep(LATE_COMMAND_POLL_SECONDS)
    log.error(
        "session %s did not run Cockpit's %s within %s; if it runs it later, it saves its value as the user's default",
        session_id, saved.command, LATE_COMMAND_LIMIT,
    )


def _watch_late(session_id: str, started_ms: int, saved: SavedDefaults, why: str) -> None:
    """Hand the user's default to a thread that puts it back once the session runs Cockpit's command
    (_put_back_when_ran), for a command still pending when Cockpit stops waiting for it."""
    log.warning("session %s %s; Cockpit puts the user's default back once the session runs %s", session_id, why, saved.command)
    threading.Thread(
        target=_put_back_when_ran, args=(session_id, started_ms, saved), daemon=True, name=f"put-back-defaults-{session_id}",
    ).start()


def _run_claude(run: Runner, account: Account, args: list[str], cwd: Path, what: str) -> str:
    """Run a `claude --bg` command on `account`; a timeout or signal leaves it unknown whether it started."""
    try:
        result = run(account, args, cwd)
    except subprocess.TimeoutExpired as exc:
        raise uncertain(f"{what} did not finish within {COMMAND_TIMEOUT_SECONDS} s") from exc
    output = _ANSI.sub("", (result.stdout or "") + (result.stderr or ""))
    if result.returncode < 0:
        raise uncertain(f"{what} was stopped by signal {-result.returncode}")
    if result.returncode != 0:
        raise DeliveryError(f"{what} exited {result.returncode}: {output.strip()[-500:]}")
    return output


def _refuse_copy(output: str, session: Session, what: str) -> None:
    """An in-place resume keeps the short id; a copy gets a new one."""
    resumed_as = {found.group(1) for pattern in (_BACKGROUNDED, _COPY) for found in pattern.finditer(output)}
    copies = sorted(resumed_as - {session.id})
    if copies:
        notes = [line.strip().removeprefix("note:").strip(" .") for line in output.splitlines() if line.strip().startswith("note:")]
        said = " ".join(f"{note}." for note in notes if note) or "none."
        raise DeliveryError(
            f"Claude started a copy, {', '.join(copies)}, with {what} instead of resuming {session.id}."
            f" Claude's note: {said} Check both sessions before retrying. Stop the copy, or answer"
            " there."
        )


@dataclass(frozen=True)
class Sent:
    via: str  # socket | resume | new
    session_id: str | None  # for a new session: its UUID once known
    detail: str


@dataclass(eq=False)
class Place:
    """One of the WORKING_LIMIT places, held by a delivery that starts a session's work until the listing shows that
    session at work (SPEC SESSION-23)."""

    session_id: str | None  # None for a new session whose UUID is not known
    sent_at: float | None  # time.monotonic() when the delivery ended; None while it is under way


@dataclass
class Deliverer:
    db_path: Path
    sockets_dir: Path
    run: Runner
    trust: Trust
    lookup: Lookup
    short_id_to_uuid: ShortIdLookup
    pick: Pick
    listed: Listed
    checkouts_dir: Path
    # Codex, or acp_agent.Agents holding Codex and the ACP agents (SPEC SESSION-30).
    codex: CodexAgent | WorkerClient | Agents | None = None
    default_provider: str = "claude"
    enabled_providers: tuple[str, ...] = ("claude",)

    def __post_init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._sending = 0
        self._sends_done = threading.Condition()
        self._places: list[Place] = []
        self._places_guard = threading.Lock()
        # The reason each waiting message last logged; a retry logs only a new or changed reason.
        self._waits: dict[int, str] = {}
        self._waits_guard = threading.Lock()

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def has_session(self, session_id: str) -> bool:
        """Whether a message to `session_id` has a session to go to: a Codex thread or ACP session Cockpit runs, or a
        Claude session on this machine."""
        if self.codex is not None and self.codex.owns(session_id):
            return True
        return self.lookup(session_id) is not None

    def wait_for_start(self, cwd: str) -> None:
        """Return once no delivery is starting a new session in `cwd`: its message then names the session."""
        with self._lock(f"new:{cwd}"):
            return

    def send(self, message_id: int) -> None:
        """Deliver one queued message and record the outcome; safe to run in a thread."""
        self._send(message_id, restart=False, past_limit=False)

    def handover(self, source: str, item_id: int) -> dict[str, Any]:
        """Stop one idle Claude writer and start its one Codex successor, preserving retries and history."""
        if "codex" not in self.enabled_providers or self.codex is None:
            raise store.Conflict("Enable Codex before handing work to it.")
        if parts.is_standing(source):
            raise store.Conflict(parts.standing().keeps)
        with self._lock(source):
            conn = db.connect(self.db_path)
            try:
                handovers.validate_item(conn, source, item_id)
                previous = handovers.status(conn, source)
                if previous is not None and previous["session_id"] is None and conn.execute(
                    "SELECT 1 FROM messages WHERE id = ? AND handover_context IS NOT NULL", (previous["message_id"],),
                ).fetchone():
                    raise store.Conflict("Retry the message that requested this agent change so its draft is kept.")
                if previous is None or (previous["state"] == "failed" and previous["session_id"] is None):
                    session = self.lookup(source)
                    if session is None:
                        raise store.NotFound("The Claude session is no longer available on this machine.")
                    if session.provider != "claude":
                        raise store.Conflict(f"This session already runs on {config.PROVIDER_NAMES[session.provider]}.")
                    if session.name in store.SWEEP_SESSION_NAMES:
                        raise store.Conflict("The sweeper keeps its own session; choose a task's Claude session.")
                    if not session.cwd or not Path(session.cwd).is_dir():
                        raise store.Conflict("The Claude session's working directory is no longer available.")
                    if session.pid is not None:
                        if not session.turn_over:
                            raise store.Conflict("Claude is still working or waiting on a dialog. Hand it to Codex once its turn and background work finish.")
                        try:
                            session = self._stop(session)
                        except DeliveryError as exc:
                            raise store.Conflict(str(exc)) from exc
                    previous = handovers.prepare(conn, session, item_id, self.db_path, None)
                elif previous["state"] == "failed":
                    store.retry_message(conn, previous["message_id"], "user")
                self.send(previous["message_id"])
                result = handovers.status(conn, source)
                assert result is not None
                result["item_ids"] = [row[0] for row in conn.execute(
                    "SELECT item_id FROM session_handover_items WHERE source_session_id = ? ORDER BY item_id", (source,),
                )]
                return result
            finally:
                conn.close()

    def start(self, name: str, target: Callable[..., None], *args: Any) -> None:
        """Run `target(*args)` on a thread of its own that `drain` waits for: a send, or work that ends in one, such
        as a Run, whose thread delivers its start message, waits for the command and then delivers its result. The
        thread counts from before it starts, so no send slips past a drain between two counted parts."""
        with self._sends_done:
            self._sending += 1

        def counted() -> None:
            try:
                target(*args)
            finally:
                self._sent()

        try:
            threading.Thread(target=counted, name=name, daemon=True).start()
        except BaseException:
            self._sent()
            raise

    def drain(self, polls: list[threading.Thread], seconds: float) -> int:
        """Wait until the polls have ended and no delivery is under way, `seconds` at most in all; returns how many
        deliveries still were. Cockpit calls it when it stops, so a restart does not cut a message off mid-send
        (SPEC MSG-5): `cockpit deploy` restarts Cockpit 3 s after it ends, while the Run that started it is still
        delivering its start message or its result. The polls are the background threads that start deliveries; they
        end once the stop begins, and a round under way finishes first, so the wait counts every delivery it starts.
        Each round retries the messages waiting on a busy or unreachable session, so a round can start deliveries."""
        deadline = time.monotonic() + seconds
        for poll in polls:
            poll.join(max(0.0, deadline - time.monotonic()))
        if running := [poll.name for poll in polls if poll.is_alive()]:
            log.error("poll(s) %s still ran after %d s; a delivery they start, the restart cuts off",
                      ", ".join(running), seconds)
        with self._sends_done:
            while self._sending and (left := deadline - time.monotonic()) > 0:
                self._sends_done.wait(left)
            return self._sending

    def restart(self, message_id: int) -> None:
        """Stop the live session the message goes to, then deliver the message, which resumes it. For a
        session held at a dialog in its terminal that Cockpit cannot answer (SPEC PERM-8)."""
        self._send(message_id, restart=True, past_limit=True)

    def places_due(self, conn, listed: list[Session]) -> list[int]:
        """The messages that waited for a place and go now (SPEC SESSION-23), longest wait first: one for each free
        place, each to a session that has a place, and each whose delivery starts no session's work any more, since
        its session works by now or is gone (that delivery then fails and says so). `listed` is a listing in which no account failed; the delivery
        looks its session up afresh before it starts."""
        with self._places_guard:
            free = WORKING_LIMIT - self._taken()
            # A session keeps the place it has for its next delivery (`_take_place`), such as the place of a delivery
            # that went back to wait when its lookup failed, so its message needs no free one.
            placed = {place.session_id for place in self._places if place.session_id is not None}
        sessions = {session.session_id: session for session in listed}
        due: list[int] = []
        for message in db.rows(conn.execute(
            "SELECT * FROM messages WHERE state = 'queued' AND capacity_since IS NOT NULL ORDER BY capacity_since, id"
        ).fetchall()):
            session_id = message["session_id"]
            if session_id in placed or not starts_work(message, sessions.get(session_id)):
                due.append(message["id"])
            elif free > 0:
                free -= 1
                due.append(message["id"])
                if session_id is not None:
                    placed.add(session_id)
        return due

    def _session(self, session_id: str | None) -> Session | None:
        """The session a message goes to, of either provider; None for a message that starts one."""
        if session_id is None:
            return None
        if self.codex is not None and self.codex.owns(session_id):
            return self.codex.lookup(session_id)
        return self.lookup(session_id)

    def _taken(self) -> int:
        """How many of the WORKING_LIMIT places are taken: the sessions the listing shows at work, and the deliveries
        that started a session's work which it does not show yet. A new session whose UUID Claude did not report
        counts twice until its place ends after PLACE_SECONDS. The caller holds `_places_guard`."""
        working = {session.session_id for session in working_sessions(self.listed())}
        now = time.monotonic()
        self._places = [
            place for place in self._places
            if place.sent_at is None or (now - place.sent_at < PLACE_SECONDS and place.session_id not in working)
        ]
        return len(working) + sum(1 for place in self._places if place.session_id not in working)

    def _take_place(self, conn, message: dict, past_limit: bool) -> Place | None:
        """A place for the delivery of `message`; None when it starts no session's work. A session that still has
        the place of an earlier delivery keeps that one, counted as under way again. Raises AtCapacity for a message
        that may wait (`may_wait`) while every place is taken or promised to a message that waits longer."""
        try:
            session = self._session(message["session_id"])
        except LookupFailed:
            # The sweeper let it go on an older listing; it keeps its place in line until listings work again.
            if message["capacity_since"] is None:
                raise
            raise AtCapacity("listing a Claude account's sessions failed") from None
        if not starts_work(message, session):
            return None
        with self._places_guard:
            taken = self._taken()
            # The session's lock lets one delivery to it run at a time, so a place it has is of one that ended.
            session_id = message["session_id"]
            kept = next((place for place in self._places if place.session_id == session_id), None)
            if session_id is not None and kept is not None:
                kept.sent_at = None
                return kept
            if not past_limit and may_wait(conn, message) and taken + held_ahead(conn, message) >= WORKING_LIMIT:
                raise AtCapacity(f"{taken} sessions work, and at most {WORKING_LIMIT} work at once")
            place = Place(message["session_id"], None)
            self._places.append(place)
            return place

    def _deliver_in_place(self, conn, message: dict, text: str, restart: bool, waited: bool, past_limit: bool) -> Sent:
        """`_deliver`, counted among the working sessions from before it starts (SPEC SESSION-23). A delivery that
        fails keeps its place for PLACE_SECONDS too: the session may have started all the same."""
        place = self._take_place(conn, message, past_limit)
        session_id = None
        try:
            sent = self._deliver(message, text, restart, waited)
            session_id = sent.session_id
            return sent
        finally:
            if place is not None:
                with self._places_guard:
                    place.session_id = place.session_id or session_id
                    place.sent_at = time.monotonic()

    def archive(self, archive_id: int) -> None:
        """Stop the session of one of the user's archives (SPEC SESSION-4) whose turn on Cockpit's message is
        over (archives_due), and record the outcome; safe to run in a thread. Once every item the stopped session
        belongs to is closed, Cockpit takes it off `claude agents` (removals.py); Claude keeps its conversation."""
        conn = db.connect(self.db_path)
        try:
            archive = db.row(conn.execute("SELECT * FROM session_archives WHERE id = ?", (archive_id,)).fetchone())
            if archive is None:
                raise LookupError(f"session archive {archive_id} does not exist")
            with self._lock(archive["session_id"]):
                # The session may have kept itself, or the user reopened the step, since the poll listed it. The
                # archive is claimed in one write before the stop, so a cancel lands either before it (no stop) or
                # after the stop, as a cancel of a stopped session; end_archive records the outcome. The lookup
                # comes first: when it fails, the archive stays pending for the next poll, as it does when the
                # session started another turn since the poll found its turn over.
                session = self.lookup(archive["session_id"])
                if session is not None and parts.is_standing(session.session_id):
                    end_archive(conn, archive_id, parts.standing().stop_refusal)
                    return
                if session is not None and session.alive and not session.turn_over:
                    return
                claimed = conn.execute(
                    f"UPDATE session_archives AS a SET stopped_at = ? WHERE a.id = ? AND {ARCHIVE_PENDING}",
                    (db.now_iso(), archive_id),
                )
                if claimed.rowcount == 0:
                    return
                failure = ""
                if session is not None and session.pid is not None:
                    try:
                        if session.provider != "claude" and self.codex is not None:
                            self.codex.stop(session.session_id)
                        else:
                            _run_claude(
                                self.run, config.account(session.account), ["claude", "stop", session.id],
                                Path.home(), "claude stop",
                            )
                    except Exception as exc:
                        known = isinstance(exc, (DeliveryError, CodexError))
                        failure = str(exc) if known else f"{type(exc).__name__}: {exc}"
                        log.error("archiving session %s failed: %s", archive["session_id"], failure, exc_info=not known)
                end_archive(conn, archive_id, failure)
        finally:
            conn.close()

    def close(self, session_id: str, reason: str, actor: str) -> dict[str, Any]:
        """Stop a live session the sweeper judged done, unless something in it still runs or waits
        (close_refusal), and record why. Claude keeps its conversation, so a later message resumes it.
        A session already stopped stays so, and the close is recorded all the same: it
        ended on purpose, so the usage limit's reset does not wake it (limits.ended_on_purpose). One with an open
        step is refused, as a live one is."""
        conn = db.connect(self.db_path)
        try:
            with self._lock(session_id):
                session = self.lookup(session_id)
                if session is None:
                    raise NotFound(f"no Claude session {session_id} on this machine")
                refusal = close_refusal(conn, session)
                if refusal is not None:
                    raise Conflict(f"Cockpit keeps session {session.id} {'running' if session.alive else 'open'}: {refusal}")
                if not session.alive:
                    self._record_closed(conn, session, reason, actor)
                    return {"session_id": session_id, "closed": False, "detail": f"session {session.id} was already stopped"}
                return self._stop_closed(conn, session, reason, actor)
        finally:
            conn.close()

    def close_idle(self, session_id: str, now: datetime, after: timedelta) -> dict[str, Any]:
        """Stop a session idle_stop found idle, judged again on a fresh listing under the session's lock: one that
        since started a turn, a background command or a scheduled prompt, or woke and ended a turn, keeps running."""
        conn = db.connect(self.db_path)
        try:
            with self._lock(session_id):
                session = self.lookup(session_id)
                if session is None:
                    raise NotFound(f"no Claude session {session_id} on this machine")
                reason = idle_stop(conn, session, now, after)
                if reason is None:
                    raise Conflict(f"session {session.id} is no longer idle with nothing running or waiting in it")
                closed = self._stop_closed(conn, session, reason, "cockpit")
                if session.in_flight:
                    log.warning("stopped session %s with background work it still lists: %s", session.id, reason)
                return closed
        finally:
            conn.close()

    def remove(self, session_id: str, busy: Callable[[], set[Path]]) -> None:
        """Take a finished session off `claude agents` (removals.due), judged again on a fresh listing under the
        session's lock, on every account that lists it. Its options and worktree are recorded first, for a later
        resume. When `claude rm` refuses, as for a worktree with unpushed work, the session stays listed and the
        refusal is recorded; one while Claude's background service restarts is asked again next poll. `busy` lists afresh the folders running sessions work in (removals.busy); no worktree
        is added again meanwhile (removals.WORKTREES)."""
        conn = db.connect(self.db_path)
        try:
            with self._lock(session_id), removals.WORKTREES:
                session = self.lookup(session_id)
                if session is None:
                    return
                reason = removals.keeps(conn, session, removals.pinned(config.ACCOUNTS), busy())
                if reason is not None:
                    log.info("kept session %s in `claude agents`: %s", session.id, reason)
                    return
                holders = removals.holders(config.ACCOUNTS, session)
                if not session.removed_at:
                    own = holders.pop(0)
                    tree = removals.entered(session)
                    with db.transaction(conn):
                        removals.ask(
                            conn, session, removals.job_flags(own, session.id), removals.worktree(tree) if tree else None
                        )
                    try:
                        _run_claude(self.run, own, ["claude", "rm", session.id], Path.home(), "claude rm")
                    except DeliveryError as exc:
                        if _SERVICE_RESTARTING in str(exc):
                            log.warning("left finished session %s in `claude agents` until the next poll: %s", session.id, exc)
                            return
                        with db.transaction(conn):
                            removals.refused(conn, session_id, str(exc))
                        log.warning("left finished session %s in `claude agents`: %s", session.id, exc)
                        return
                    with db.transaction(conn):
                        removals.removed(conn, session_id)
                    log.info("took finished session %s off `claude agents`", session.id)
                # A copy another account still lists, as after a move.
                for account in holders:
                    try:
                        _run_claude(self.run, account, ["claude", "rm", session.id], Path.home(), "claude rm")
                    except DeliveryError as exc:
                        if _SERVICE_RESTARTING in str(exc):
                            log.warning("left the %s account's copy of removed session %s in `claude agents` until the"
                                        " next poll: %s", account.name, session.id, exc)
                            continue
                        with db.transaction(conn):
                            removals.refused(conn, session_id, f"on the {account.name} account: {exc}")
                        log.error("left the %s account's copy of removed session %s in `claude agents`: %s",
                                  account.name, session.id, exc)
        finally:
            conn.close()

    def _stop_closed(self, conn, session: Session, reason: str, actor: str) -> dict[str, Any]:
        """Stop `session`, which the caller judged done under its lock, and record why."""
        # No resume follows, so the stop runs where it can even when the session's directory is gone.
        self._halt(session, Path.home())
        self._record_closed(conn, session, reason, actor)
        return {"session_id": session.session_id, "closed": True, "detail": f"stopped session {session.id}"}

    def _record_closed(self, conn, session: Session, reason: str, actor: str) -> None:
        with db.transaction(conn):
            patterns.record(
                conn, "session.closed", actor, None, None, None,
                {"session_id": session.session_id, "reason": reason, "idle_since": session.updated_at,
                 "in_flight": session.in_flight},
            )
        log.info("%s closed session %s: %s", actor, session.id, reason)

    def move(
        self, session_id: str, account_name: str, actor: str, checkouts_dir: Path, waited_since: str | None
    ) -> dict[str, Any]:
        """Move a Claude session to another account, as the user decided (moves.py, SPEC SESSION-18). A live session whose
        turn is over is stopped on its old account first; for one that is busy the move waits (`waits`), and
        Cockpit carries it out once its turn is over (moves.waits_due). A session the usage limit stopped gets a
        message to continue, which resumes it on the new account: returned as `message_id` for the caller to
        deliver. `waited_since`: for a waiting move Cockpit carries out, the wait's `asked_at`; the move happens
        only while that wait still stands, so one the user replaced or ended meanwhile does nothing. None for an
        ask."""
        if parts.is_standing(session_id):
            raise Conflict(parts.standing().keeps)
        try:
            account = config.account(account_name)
        except LookupError as exc:
            raise Invalid(str(exc)) from exc
        if accounts.retired(account):
            raise Conflict(f"the {account.name} Claude account is retired; sessions no longer run on it")
        if account not in accounts.in_use(config.ACCOUNTS, []):
            raise Conflict(f"the {account.name} Claude account has no sign-in; sign it in first")
        if accounts.signed_out(account, datetime.now(UTC)):
            raise Conflict(f"the {account.name} Claude account is signed out; sign it in again first")
        conn = db.connect(self.db_path)
        try:
            with self._lock(session_id):
                try:
                    session = self.lookup(session_id)
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    # A failed listing leaves open which account's copy runs; moving then could leave it running.
                    raise ListingFailed(f"not moved: listing Claude sessions failed: {exc}") from exc
                if waited_since is not None and moves.standing_wait(conn, session_id, account.name, waited_since) is None:
                    return {"session_id": session_id, "moved": False, "waits": False, "message_id": None,
                            "detail": f"the move of session {session_id[:8]} to {account.name} no longer waits"}
                if session is None:
                    raise NotFound(f"no Claude session {session_id} on this machine")
                if session.provider != "claude":
                    raise Conflict(f"session {session.id} is a {session.provider} session; only Claude sessions move")
                if session.account == account.name:
                    with db.transaction(conn):
                        moves.end_wait(conn, session_id, None)
                    return {"session_id": session_id, "moved": False, "waits": False, "message_id": None,
                            "detail": f"session {session.id} is already on the {account.name} account"}
                if session.alive:
                    # The stop on the old account would end whatever still runs in it.
                    if not session.job_state:
                        raise Conflict(f"session {session.id} is not a background session; move it from its terminal")
                    if not session.turn_over:
                        with db.transaction(conn):
                            moves.wait(conn, session_id, account.name, actor)
                        held = " and ".join(session.busy_with)
                        log.info("%s's move of session %s to %s waits: it has %s", actor, session.id, account.name, held)
                        return {"session_id": session_id, "moved": False, "waits": True, "message_id": None,
                                "detail": f"session {session.id} still has {held}; Cockpit moves it to the"
                                          f" {account.name} account once that is over"}
                    self._halt(session, Path.home())
                with db.transaction(conn):
                    # Read in the move's transaction, so a continue limits.sync queued meanwhile is the only one.
                    stopped_on_limit = bool(limits.waiting(conn, [session], datetime.now(UTC)))
                    pending = conn.execute(
                        "SELECT id FROM messages WHERE session_id = ? AND state = 'queued'"
                        " AND quota_recovery_stop IS NOT NULL ORDER BY id LIMIT 1", (session_id,),
                    ).fetchone()
                    moves.record(conn, session_id, account.name)
                    moves.end_wait(conn, session_id, None)
                    patterns.record(
                        conn, "session.moved", actor, None, None, None,
                        {"session_id": session_id, "from": session.account, "to": account.name},
                    )
                    message_id = None
                    if stopped_on_limit or pending is not None:
                        text = limits.CONTINUE.format(why=f"{user_name()} moved you to the {account.name} account")
                        if pending is not None:
                            message_id = pending["id"]
                            conn.execute("UPDATE messages SET quota_recovery_stop = NULL, text = ? WHERE id = ?",
                                         (text, message_id))
                        else:
                            message_id = create_message(conn, "cockpit", text, {"session_id": session_id}, checkouts_dir)["id"]
                moves.close_steps(conn, session_id)
                log.info("%s moved session %s from %s to %s", actor, session.id, session.account, account.name)
                return {"session_id": session_id, "moved": True, "waits": False, "message_id": message_id,
                        "detail": f"moved session {session.id} to the {account.name} account"}
        finally:
            conn.close()

    def _send(self, message_id: int, restart: bool, past_limit: bool) -> None:
        with self.count_delivery():
            self._send_counted(message_id, restart, past_limit)

    @contextmanager
    def count_delivery(self) -> Iterator[None]:
        with self._sends_done:
            self._sending += 1
        try:
            yield
        finally:
            self._sent()

    def _sent(self) -> None:
        with self._sends_done:
            self._sending -= 1
            self._sends_done.notify_all()

    def _wait(self, ids: list[int], reason: str) -> None:
        with self._waits_guard:
            changed = [each for each in ids if self._waits.get(each) != reason]
            self._waits.update(dict.fromkeys(ids, reason))
        if changed:
            log.info("message(s) %s %s", changed, reason)

    def _end_wait(self, ids: list[int], outcome: str) -> None:
        with self._waits_guard:
            ended = [each for each in ids if self._waits.pop(each, None) is not None]
        if ended:
            log.info("message(s) %s stopped waiting: %s", ended, outcome)

    def end_settled_waits(self, conn) -> None:
        """Log the end of each wait that ended outside a delivery attempt, such as a dismissal, Take back or a
        quota cancel, which mark the message failed without a retry seeing it."""
        with self._waits_guard:
            ids = list(self._waits)
        if not ids:
            return
        states = dict(conn.execute(
            f"SELECT id, state FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids
        ).fetchall())
        for each in ids:
            if states.get(each) not in ("queued", "sending"):
                self._end_wait([each], states.get(each) or "gone")

    def _send_counted(self, message_id: int, restart: bool, past_limit: bool) -> None:
        conn = db.connect(self.db_path)
        try:
            message = db.row(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())
            if message is None:
                raise LookupError(f"message {message_id} does not exist")
            if message["quota_recovery_stop"] and limits.cancel_stale(conn, message, self._session(message["session_id"]), datetime.now(UTC)):
                self._end_wait([message_id], "cancelled")
                return
            if message["session_id"] is not None:
                handover = handovers.status(conn, message["session_id"])
                if handover is not None and handover["session_id"] is not None:
                    transferred = message["item_id"] is None or conn.execute(
                        "SELECT 1 FROM session_handover_items WHERE source_session_id = ? AND item_id = ?",
                        (message["session_id"], message["item_id"]),
                    ).fetchone()
                    if transferred:
                        conn.execute("UPDATE messages SET session_id = ? WHERE id = ?", (handover["session_id"], message_id))
                        message["session_id"] = handover["session_id"]
            key = message["session_id"] or f"new:{message['new_cwd']}"
            taken_over = False
            with self._lock(key):
                # A handover may have rerouted this row while its delivery waited for the source's lock.
                current = conn.execute("SELECT session_id FROM messages WHERE id = ?", (message_id,)).fetchone()
                if current is not None and current["session_id"] != message["session_id"]:
                    self._send_counted(message_id, restart, past_limit)
                    return
                current_session = self._session(message["session_id"]) if message["quota_recovery_stop"] else None
                with db.transaction(conn):
                    if limits.cancel_stale(conn, store.get_message(conn, message_id), current_session, datetime.now(UTC)):
                        self._end_wait([message_id], "cancelled")
                        return
                    claimed = conn.execute(
                        "UPDATE messages SET state = 'sending' WHERE id = ? AND state = 'queued' AND take_back_until IS NULL",
                        (message_id,),
                    )
                if claimed.rowcount == 0:
                    log.warning("message %s is no longer queued, or still waits for Take back; not sent", message_id)
                    self._end_wait([message_id], "no longer queued")
                    return
                # From the claim on, a failure records the claimed messages as failed, so none stays 'sending'.
                batch, ids = [message], [message_id]
                try:
                    # Read again once claimed: a follow-up (MSG-10) may have joined its text since the read above.
                    message = db.row(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())
                    assert message is not None  # the claim above just updated its row
                    if message["session_id"] is not None and handovers.held(conn, message["session_id"]):
                        if handovers.status(conn, message["session_id"])["session_id"] is not None:
                            raise DeliveryError("This task was closed or reassigned before the agent transfer; its old message was left undelivered.")
                        raise Waiting("this session is changing agent")
                    if message["session_id"] is not None and handovers.awaits_context(conn, message["session_id"], message_id):
                        raise Waiting("the new agent must receive its original context before later messages")
                    # Before the claim: an answer that comes in after this check already waits, so the claim takes
                    # it along.
                    if message["author"] == "user" and not restart and _ask_answering(conn, message["session_id"]):
                        raise Waiting("a copy of the session still answers a quick question, which goes with it")
                    batch = _in_order(conn, [message, *_claim_waiting(conn, message)])
                    ids = [each["id"] for each in batch]
                    if message["as_prompt"] and not restart and _older_waits(conn, message):
                        raise Waiting(f"an older message of {user_name()}'s to this session waits")
                    if not restart and all(from_ask(conn, each["id"]) for each in batch) and _holds_asks(self.lookup(message["session_id"])):
                        raise Waiting("an Ask's question and answer wait for the session's turn to end for good")
                    now = datetime.now(UTC)
                    waited = message["as_prompt"] and any(waited_out(conn, each, now) for each in batch)
                    # A takeover's new session joins its task through `_attach_takeover` alone, which leaves out a
                    # task closed or reassigned while the session started.
                    takeover = handovers.gone_source(conn, message) is not None
                    try:
                        sent = self._deliver_in_place(conn, message, compose_batch(conn, batch), restart, waited, past_limit)
                    except SessionGone as gone:
                        # Inside the outer try, so a failure to prepare the takeover marks the claimed batch failed.
                        self._take_over(conn, message, gone.session_id, ids)
                        taken_over = True
                except Waiting as wait:
                    with db.transaction(conn):
                        conn.executemany(
                            "UPDATE messages SET state = 'queued', capacity_since = NULL,"
                            " waits_since = COALESCE(waits_since, ?) WHERE id = ?",
                            [(db.now_iso(), each) for each in ids],
                        )
                    self._wait(ids, f"wait: {wait}")
                    return
                except AtCapacity as wait:
                    with db.transaction(conn):
                        conn.executemany(
                            "UPDATE messages SET state = 'queued', waits_since = NULL,"
                            " capacity_since = COALESCE(capacity_since, ?) WHERE id = ?",
                            [(db.now_iso(), each) for each in ids],
                        )
                    self._wait(ids, f"wait for a place: {wait}")
                    return
                except Exception as exc:
                    detail = str(exc) if isinstance(exc, DeliveryError) else f"{type(exc).__name__}: {exc}"
                    log.error("message(s) %s failed: %s", ids, detail, exc_info=not isinstance(exc, DeliveryError))
                    with db.transaction(conn):
                        for each in batch:
                            conn.execute("UPDATE messages SET state = 'failed', detail = ? WHERE id = ?", (detail, each["id"]))
                            patterns.record(
                                conn, "message.failed", each["author"], each["item_id"], each["step_id"], None,
                                {"message_id": each["id"], "detail": detail},
                            )
                    self._end_wait(ids, "failed")
                    return
                else:
                    if not taken_over:
                        with db.transaction(conn):
                            for each in batch:
                                conn.execute(
                                    "UPDATE messages SET state = 'sent', via = ?, detail = ?, sent_at = ?,"
                                    " session_id = COALESCE(session_id, ?) WHERE id = ?",
                                    (sent.via, sent.detail + _together(ids, each["id"]), db.now_iso(), sent.session_id, each["id"]),
                                )
                                patterns.record(
                                    conn, "message.sent", each["author"], each["item_id"], each["step_id"], None,
                                    {"message_id": each["id"], "via": sent.via},
                                )
                                if each["item_id"] is not None:
                                    joins = sent.via == "new" and not takeover
                                    _after_send(conn, each, sent.via == "new", sent.session_id if joins else None)
                        self._end_wait(ids, "sent")
            if taken_over:
                # Outside the gone session's lock: starting the new session takes its folder's lock, and a transfer's
                # retry takes these two locks in the other order.
                self._send_counted(message_id, restart, past_limit)
        finally:
            conn.close()

    def _take_over(self, conn, message: dict, gone: str, ids: list[int]) -> None:
        """Make `message` the first prompt of a new Claude session on its task, in place of session `gone`, which is
        gone from this machine (SPEC MSG-20). The new session starts where `gone` started, else where a new session
        for the item starts. The handover row from `gone` routes later messages to the new session once
        `_attach_takeover` names it. The other messages claimed with this one wait for that."""
        item = store.get_item(conn, message["item_id"])
        started = conn.execute(
            "SELECT new_cwd FROM messages WHERE session_id = ? AND new_cwd IS NOT NULL ORDER BY id LIMIT 1", (gone,),
        ).fetchone()
        cwd = (started[0] if started is not None and started[0] in store.checkouts(conn, self.checkouts_dir)
               else wakes.checkout(conn, item, {}, self.checkouts_dir))
        others = [each for each in ids if each != message["id"]]
        with db.transaction(conn):
            conn.execute(
                "UPDATE messages SET session_id = NULL, new_cwd = ?, new_name = ?, provider = 'claude', state = 'queued',"
                " waits_since = NULL, capacity_since = NULL WHERE id = ?",
                (cwd, item["title"][:store.NEW_SESSION_NAME_CHARS], message["id"]),
            )
            # An earlier takeover whose message was dismissed, or whose new session is gone too (see `_deliver`).
            conn.execute("DELETE FROM session_handover_items WHERE source_session_id = ?", (gone,))
            conn.execute("DELETE FROM session_handovers WHERE source_session_id = ?", (gone,))
            conn.execute(
                "INSERT INTO session_handovers (source_session_id, message_id, created_at) VALUES (?, ?, ?)",
                (gone, message["id"], db.now_iso()),
            )
            conn.executemany(
                "UPDATE messages SET state = 'queued', waits_since = COALESCE(waits_since, ?) WHERE id = ?",
                [(db.now_iso(), each) for each in others],
            )
        log.warning("message %s: Claude session %s is gone from this machine; a new session in %s takes item %s over",
                    message["id"], gone, cwd, message["item_id"])
        if others:
            self._wait(others, "wait: this session is changing agent")

    def _attach_takeover(self, message: dict, sent: Sent) -> None:
        """Give every open task of the gone session that `message` took over (`_take_over`) to the new session `sent`
        started, as an agent transfer does: the handover trigger moves the items' sessions, their open steps and the
        messages waiting on them there."""
        conn = db.connect(self.db_path)
        try:
            gone = handovers.gone_source(conn, message)
            if gone is None:
                return
            if sent.session_id is None:
                # Failed, so Retry can start the takeover again; recorded as sent, every later message to the gone
                # session would fail for good.
                raise uncertain(sent.detail.rstrip("."))
            session_id = sent.session_id
            with db.transaction(conn):
                owned = handovers.items(conn, gone)
                if any(item["id"] == message["item_id"] for item in owned):
                    conn.executemany("INSERT INTO session_handover_items (source_session_id, item_id) VALUES (?, ?)",
                                     [(gone, item["id"]) for item in owned])
                    conn.execute("UPDATE messages SET session_id = ? WHERE id = ?", (session_id, message["id"]))
                else:
                    conn.execute("DELETE FROM session_handovers WHERE message_id = ?", (message["id"],))
                    log.warning("message %s started session %s for item %s, which session %s no longer owns; nothing"
                                " else moves to it", message["id"], session_id, message["item_id"], gone)
        finally:
            conn.close()

    def _deliver(self, message: dict, text: str, restart: bool, waited: bool) -> Sent:
        message, text = self._next_turn(message, text)
        if message["fork_of"] is not None and message["session_id"] is None:
            return self._fork(message["id"], message["fork_of"], message["new_name"], text)
        if message["session_id"] is None:
            provider = message.get("provider") or self.default_provider
            if provider not in self.enabled_providers:
                raise DeliveryError(f"{provider} is not enabled in setup.toml")
            if provider != "claude":
                # Codex, or an ACP agent (SPEC SESSION-30): self.codex holds them all (acp_agent.Agents).
                name = config.PROVIDER_NAMES[provider]
                if self.codex is None:
                    raise DeliveryError(f"{name} is not enabled in setup.toml")
                options = message["new_options"] or {}
                offered = config.SESSION_OPTIONS[provider]
                start = (message["id"], Path(message["new_cwd"]), message["new_name"], text,
                         options.get("model") or offered["models"][0][0], options.get("effort") or offered["effort"],
                         options.get("speed") or "standard")
                try:
                    if isinstance(self.codex, Agents):
                        sid = self.codex.start_for_message(*start, provider=provider)
                    elif provider == "codex":
                        sid = self.codex.start_for_message(*start)
                    else:
                        raise DeliveryError(f"{name} is not enabled in setup.toml")
                except CodexError as exc:
                    if exc.session_id is not None:
                        conn = db.connect(self.db_path)
                        try:
                            with db.transaction(conn):
                                conn.execute("UPDATE messages SET session_id = ? WHERE id = ?", (exc.session_id, message["id"]))
                                if message["item_id"] is not None:
                                    _after_send(conn, message, True, exc.session_id)
                        finally:
                            conn.close()
                    raise DeliveryError(str(exc)) from exc
                return Sent("new", sid, "started a Codex thread" if provider == "codex" else f"started a {name} session")
            if message.get("handover_context"):
                # A command-only first resume obtains Claude's UUID without calling a model. Ownership must be
                # attached before the real prompt can run, just as the independent Codex worker already does.
                effort = (message["new_options"] or {}).get("effort") or NEW_SESSION_EFFORT
                with kept_defaults("effort", effort) as saved:
                    started_ms = int(time.time() * 1000)
                    sent = self._start_new(message["id"], Path(message["new_cwd"]), message["new_name"],
                                           saved.command, message["new_options"] or {})
                    if sent.session_id is None:
                        raise uncertain(
                            f"Claude started for this transfer, but its UUID could not be found; if the session runs"
                            f" {saved.command} after now, it saves {effort} as the user's default effort"
                        )
                    self._command_ran(sent.session_id, started_ms, saved)
                conn = db.connect(self.db_path)
                try:
                    with db.transaction(conn):
                        conn.execute("UPDATE messages SET session_id = ? WHERE id = ?", (sent.session_id, message["id"]))
                    resumed = store.get_message(conn, message["id"])
                finally:
                    conn.close()
                result = self._deliver(resumed, text, False, False)
                return Sent("new", sent.session_id, result.detail)
            sent = self._start_new(message["id"], Path(message["new_cwd"]), message["new_name"], text, message["new_options"] or {})
            self._attach_takeover(message, sent)
            return sent
        conn = db.connect(self.db_path)
        try:
            is_codex = conn.execute("SELECT 1 FROM codex_threads WHERE session_id = ?", (message["session_id"],)).fetchone()
            acp = conn.execute("SELECT provider FROM acp_sessions WHERE session_id = ?", (message["session_id"],)).fetchone()
        finally:
            conn.close()
        if is_codex and (self.codex is None or not self.codex.owns(message["session_id"])):
            raise DeliveryError(
                "This message goes to a Codex thread, and Codex is not enabled in setup.toml. Cockpit cannot deliver"
                " it to Claude instead."
            )
        if acp is not None and (self.codex is None or not self.codex.owns(message["session_id"])):
            name = config.PROVIDER_NAMES[acp["provider"]]
            raise DeliveryError(f"This message goes to a {name} session, and {name} is not enabled in setup.toml."
                                " Cockpit cannot deliver it to Claude instead.")
        if self.codex is not None and self.codex.owns(message["session_id"]):
            session = self.codex.lookup(message["session_id"])
            name = config.PROVIDER_NAMES.get(session.provider if session is not None else "codex", "Codex")
            if session is not None and session.working_now and not restart and not waited:
                raise Waiting(f"{name} is in the middle of a turn")
            if session is not None and session.waits_on_dialog and not restart:
                raise Waiting(f"answer the pending {name} request before sending another message")
            if session is not None:
                self._folder_back(session)
            try:
                if message["new_cwd"] is None and message["new_options"] and not is_codex:
                    raise DeliveryError(f"A {name} session keeps the model it started with; start a new session for"
                                        " another model.")
                if message["new_cwd"] is None and message["new_options"]:
                    conn = db.connect(self.db_path)
                    try:
                        current = dict(conn.execute("SELECT model, effort, speed FROM codex_threads WHERE session_id = ?",
                                                    (message["session_id"],)).fetchone())
                        chosen = {key: message["new_options"].get(key) or current[key] for key in current}
                        if chosen != current:
                            # stop is part of the old worker protocol: it unsubscribes this thread and clears its
                            # loaded cache, so its next send resumes with the registry's new options.
                            self.codex.stop(message["session_id"])
                            conn.execute("UPDATE codex_threads SET model = ?, effort = ?, speed = ? WHERE session_id = ?",
                                         (chosen["model"], chosen["effort"], chosen["speed"], message["session_id"]))
                    finally:
                        conn.close()
                self.codex.send(message["session_id"], text, restart=restart or waited)
            except StillWorking as exc:
                raise Waiting(str(exc)) from exc
            except CodexError as exc:
                raise DeliveryError(str(exc)) from exc
            return Sent("resume", message["session_id"], f"sent a prompt to {name}")
        if "claude" not in self.enabled_providers:
            raise DeliveryError("Claude is not enabled in setup.toml")
        try:
            session = self.lookup(message["session_id"])
        except LookupFailed:
            # As in `_take_place`: a message let go for a place keeps its place in line until listings work again.
            if message["capacity_since"] is None:
                raise
            raise AtCapacity("listing a Claude account's sessions failed") from None
        gone = f"No Claude session {message['session_id']} on this machine"
        if (session is not None and session.pid is None and not parts.is_standing(session.session_id)
                and not has_conversation(session.session_id)):
            # Every resume of it would fail, so the task moves to a new session as for an unlisted one.
            gone = f"Claude deleted the conversation of session {message['session_id']}"
            session = None
        if session is None:
            if message["item_id"] is None or message.get("handover_context"):
                raise DeliveryError(gone)
            conn = db.connect(self.db_path)
            try:
                earlier = handovers.status(conn, message["session_id"])
                took_over = dismissed = False
                if earlier is not None:
                    earlier_message = store.get_message(conn, earlier["message_id"])
                    took_over = handovers.gone_source(conn, earlier_message) is not None
                    dismissed = earlier_message["dismissed_at"] is not None
            finally:
                conn.close()
            if earlier is None or (took_over and (dismissed or (
                    earlier["session_id"] is not None and self.lookup(earlier["session_id"]) is None))):
                raise SessionGone(message["session_id"])
            if took_over and earlier["state"] == "failed":
                raise DeliveryError(f"{gone}. Message {earlier['message_id']} takes its task over in a new session;"
                                    " retry that message first")
            raise DeliveryError(f"{gone}, and message {earlier['message_id']} already moves its work to another session"
                                f" ({earlier['state']}); Cockpit left this message unsent")
        if message.get("handover_context") and message["new_cwd"] is not None:
            session = self._handover_ready(message["id"], session)
        if parts.is_standing(session.session_id):
            return self._to_standing(session, text, parts.standing())
        resumed = "resumed the stopped session in the background"
        lowered = ""
        if restart and session.pid is not None:
            if session.turn_over:
                note = ""
            elif session.asks_user or turn_ended(session.session_id):
                note = "\n\n" + AFTER_TURN
            else:
                note = "\n\n" + CUT_SHORT
            session = self._stop(session)
            resumed = "stopped the session at once and resumed it with the message as its prompt"
            text += note
        elif message["as_prompt"] and session.pid is not None:
            if session.turn_over:
                session = self._stop(session)
                resumed = (
                    f"stopped the session once its turn was over and resumed it with {user_name()}'s message as its prompt"
                )
            elif session.asks_user:
                resumed = (
                    f"stopped the session, whose turn had ended on a question for {user_name()} while its background work"
                    " ran on, and resumed it with the message as its prompt"
                )
                session = self._stop(session)
                text += "\n\n" + AFTER_TURN
            elif background_only(session):
                resumed = (
                    "stopped the session, whose turn had ended while its background work ran on, and resumed it with"
                    " the message as its prompt"
                )
                session = self._stop(session)
                text += "\n\n" + AFTER_TURN
            elif waited:
                resumed = (
                    f"stopped the session after {user_name()}'s message waited {WAIT_LIMIT.seconds // 60} min for its"
                    " turn to end, and resumed it with the message as its prompt"
                )
                session = self._stop(session)
                text += "\n\n" + CUT_SHORT
            elif session.runs_subagent:
                raise Waiting(f"a subagent of session {session.id} runs in the background")
            else:
                raise Waiting(f"session {session.id} is in the middle of a turn")
        if session.pid is not None and self._retired_effort(session) and session.turn_over:
            # Its turn is over and nothing runs in it, so the stop cuts nothing off; the message then goes over the
            # socket as it would have.
            session = self._lower_effort(self._stop(session))
            lowered = LOWERED
        if session.pid is not None:
            try:
                write_to_socket(self._socket(session), text)
            except SocketUnreachable as exc:
                raise DeliveryError(f"Could not reach the live session's socket (pid {session.pid}): {exc}") from exc
            except OSError as exc:
                raise uncertain(f"writing to the live session (pid {session.pid}) failed: {exc}") from exc
            return Sent("socket", session.session_id, f"written to the live session (pid {session.pid}){lowered}")
        self._folder_back(session)
        if message["new_cwd"] is None and message["new_options"]:
            for key in ("model", "effort"):
                value = message["new_options"].get(key)
                if value:
                    session = self._change_option(session, key, value)
        if self._retired_effort(session) and not (message["new_options"] or {}).get("effort"):
            session = self._stop(self._lower_effort(session))
            lowered = LOWERED
        account = config.account(session.account)
        self.trust(account, Path(session.cwd))
        # No other flags for a listed session: it keeps the options it started with, and a resume that passes any
        # makes Claude start a copy instead of continuing it. A session Cockpit removed has no job file left, so its
        # resume passes the options it had and continues under its own id (_resume).
        since = db.now_iso()
        output = _run_claude(self.run, account, self._resume(session, text), Path(session.cwd), "claude --bg --resume")
        _refuse_copy(output, session, "this message")
        self._wait_for_prompt(session.session_id, prefixed(message["author"], message["text"]), since)
        return Sent("resume", session.session_id, resumed + lowered)

    def _folder_back(self, session: Session) -> None:
        """Add back the worktree a removal deleted under `session`, its own or one it shared, and fail when its
        folder is still gone: an agent started there would fail with a message that blames its install."""
        conn = db.connect(self.db_path)
        try:
            removals.restore(conn, session.session_id, session.cwd)
        except RuntimeError as exc:
            raise DeliveryError(f"The session's worktree was removed with a finished session, and {exc}") from exc
        finally:
            conn.close()
        if not session.cwd or not Path(session.cwd).is_dir():
            raise DeliveryError(f"The session's directory {session.cwd!r} no longer exists, so it cannot be resumed")

    def _next_turn(self, message: dict, text: str) -> tuple[dict, str]:
        """Turn a provider change into the same durable draft's initial context prompt."""
        if message.get("provider") is None:
            return message, text
        conn = db.connect(self.db_path)
        source_lock = None
        try:
            pending = conn.execute(
                "SELECT source_session_id FROM session_handovers WHERE message_id = ? AND target_session_id IS NULL",
                (message["id"],),
            ).fetchone() if message.get("handover_context") else None
            source = pending[0] if pending else message["session_id"]
            if source is None:
                return message, text
            if pending:
                # A failed thread creation leaves the draft without a target UUID. Its retry is serialized on
                # the new-session folder; also wait for any recovery already running under the source's lock.
                source_lock = self._lock(source)
                source_lock.acquire()
            session = self.codex.lookup(source) if self.codex is not None and self.codex.owns(source) else self.lookup(source)
            if session is None:
                if message["provider"] == "claude" and pending is None and not (self.codex is not None and self.codex.owns(source)):
                    # A Claude model or effort picked for a gone Claude session: no change of agent, so the gone
                    # session's task goes to a new session (SPEC MSG-20).
                    return message, text
                raise DeliveryError("The source session is no longer available on this machine.")
            if session.provider == message["provider"] and pending is None:
                return message, text
            if {session.provider, message["provider"]} & set(config.ACP_PROVIDERS):
                raise DeliveryError(f"A {config.PROVIDER_NAMES[session.provider]} session keeps its agent; start a new"
                                    f" {config.PROVIDER_NAMES[message['provider']]} session instead.")
            if message["provider"] not in self.enabled_providers:
                raise DeliveryError(f"{message['provider']} is not enabled")
            if parts.is_standing(source) or session.name in store.SWEEP_SESSION_NAMES:
                raise DeliveryError("Choose a task session to change its agent.")
            if (session.alive and not session.turn_over) or session.working_now or session.runs_subagent:
                raise Waiting("the source agent's turn and background work must finish before changing agent")
            self._folder_back(session)
            item_id = message["item_id"]
            if item_id is None:
                associated = handovers.items(conn, source)
                if not associated:
                    raise DeliveryError("Choose an open task owned by this session to change its agent.")
                item_id = associated[0]["id"]
                conn.execute("UPDATE messages SET item_id = ? WHERE id = ?", (item_id, message["id"]))
            if session.provider == "codex" or session.pid is not None:
                session = self._stop(session)
            handovers.prepare(conn, session, item_id, self.db_path, message)
            prepared = store.get_message(conn, message["id"])
            return prepared, compose(conn, prepared)
        finally:
            if source_lock is not None:
                source_lock.release()
            conn.close()

    def _handover_ready(self, message_id: int, session: Session) -> Session:
        """Wait for bootstrap readiness; persist its UUID so a retry recognizes a subsequently stopped target."""
        conn = db.connect(self.db_path)
        key = f"handover_bootstrap:{message_id}"
        try:
            ready = db.kv_get(conn, key) == session.session_id
            deadline = time.monotonic() + RESUME_SETTLE_SECONDS
            current = None
            while time.monotonic() < deadline:
                current = self.lookup(session.session_id)
                if current is not None:
                    if current.waits_on_dialog:
                        raise Waiting("answer the new Claude session's startup dialog before transferring the work")
                    if ready and current.pid is None:
                        return current
                    if current.turn_over:
                        db.kv_set(conn, key, current.session_id)
                        return current
                time.sleep(RESUME_POLL_SECONDS)
            if current is not None and current.pid is None and not ready:
                raise DeliveryError(
                    f"Claude session {session.id} has no running process, and Cockpit could not confirm its startup"
                    " command finished."
                    " The transferred message was not sent."
                )
            raise Waiting("the new Claude session must finish its startup command before receiving the transferred work")
        finally:
            conn.close()

    def _change_option(self, session: Session, key: str, value: str) -> Session:
        """Apply a Claude command without a model call, then stop before the user's real prompt."""
        if key == "effort" and session.effort == value:
            return session
        account = config.account(session.account)
        command = f"/{key} {value}"
        self.trust(account, Path(session.cwd))
        allowed = (
            allowed_switch(account.folder / "settings.json", session.session_id, value) if key == "model" else nullcontext()
        )
        with kept_defaults(key, value) as saved, allowed:
            started_ms = int(time.time() * 1000)
            output = _run_claude(self.run, account, self._resume(session, command), Path(session.cwd), command)
            _refuse_copy(output, session, command)
            deadline = time.monotonic() + RESUME_SETTLE_SECONDS
            while time.monotonic() < deadline:
                resumed = self.lookup(session.session_id)
                applied = key == "effort" and resumed is not None and resumed.pid is not None and resumed.effort == value
                if key == "model" and resumed is not None and resumed.pid is not None:
                    flags = removals.job_flags(account, session.id)
                    applied = "--model" in flags[:-1] and flags[flags.index("--model") + 1] == value
                if applied:
                    assert resumed is not None
                    self._command_ran(session.session_id, started_ms, saved)
                    break
                time.sleep(RESUME_POLL_SECONDS)
            else:
                _watch_late(session.session_id, started_ms, saved, f"did not confirm {command} within {RESUME_SETTLE_SECONDS} s")
                raise DeliveryError(f"Claude did not confirm {command}; the message was not sent.")
        return self._stop(resumed)

    def _socket(self, session: Session) -> Path:
        """Where the live session's process listens: the path Claude records in the account's sessions/<pid>.json,
        under XDG_RUNTIME_DIR or, for a process started without that variable, under /tmp. A release that records
        none listens in `sockets_dir`."""
        record = config.account(session.account).folder / "sessions" / f"{session.pid}.json"
        try:
            recorded = json.loads(record.read_text()).get("messagingSocketPath")
        except FileNotFoundError:
            recorded = None
        return Path(recorded) if recorded else self.sockets_dir / f"{session.pid}.sock"

    def _to_standing(self, session: Session, text: str, standing: parts.Standing) -> Sent:
        """Write every message over the standing session's socket at once; its supervisor brings it back if down."""
        if session.pid is None:
            raise Waiting(standing.not_running.format(name=session.name or standing.unnamed))
        try:
            write_to_socket(self._socket(session), text)
        except SocketUnreachable as exc:
            raise Waiting(standing.socket_unreachable.format(error=exc)) from exc
        except OSError as exc:
            raise uncertain(f"writing to the live session (pid {session.pid}) failed: {exc}") from exc
        return Sent("socket", session.session_id, standing.written.format(pid=session.pid))

    def _retired_effort(self, session: Session) -> bool:
        """Whether the session runs at RETIRED_EFFORT without the user having picked it when it started (SPEC
        SESSION-22): a picked effort stays."""
        if session.effort != RETIRED_EFFORT:
            return False
        conn = db.connect(self.db_path)
        try:
            return chosen_effort(conn, session.session_id) != RETIRED_EFFORT
        finally:
            conn.close()

    def _lower_effort(self, session: Session) -> Session:
        """Resume the stopped session with the command `/effort NEW_SESSION_EFFORT` and return it running at that
        effort. Claude Code runs the command without calling the model and keeps the effort in the session's
        options, so every later turn and resume keeps it; the user's default effort stays as it was
        (kept_defaults). The session then shows as working, with no turn under way, until its next message."""
        command = f"/effort {NEW_SESSION_EFFORT}"
        account = config.account(session.account)
        self.trust(account, Path(session.cwd))
        with kept_defaults("effort", NEW_SESSION_EFFORT) as saved:
            started_ms = int(time.time() * 1000)
            output = _run_claude(
                self.run, account, self._resume(session, command), Path(session.cwd), f"claude --bg --resume with {command}"
            )
            _refuse_copy(output, session, command)
            deadline = time.monotonic() + RESUME_SETTLE_SECONDS
            while time.monotonic() < deadline:
                resumed = self.lookup(session.session_id)
                if resumed is not None and resumed.pid is not None and resumed.effort == NEW_SESSION_EFFORT:
                    self._command_ran(session.session_id, started_ms, saved)
                    log.info("moved session %s from %s to %s effort", session.id, session.effort, NEW_SESSION_EFFORT)
                    return resumed
                time.sleep(RESUME_POLL_SECONDS)
            _watch_late(session.session_id, started_ms, saved, f"did not confirm {command} within {RESUME_SETTLE_SECONDS} s")
        raise DeliveryError(
            f"Cockpit resumed the session with {command} to move it from {session.effort} to {NEW_SESSION_EFFORT}"
            f" effort. After {RESUME_SETTLE_SECONDS} s its process still did not show the new effort. The message"
            " was not sent."
        )

    def _command_ran(self, session_id: str, started_ms: int, saved: SavedDefaults) -> None:
        """Wait until the session's transcript shows the output of the command Cockpit typed at `started_ms`, and then
        for Claude's save of it (_wait_for_save), so kept_defaults puts the user's default back for good. When the command waits on a
        startup dialog, or shows nothing within RESUME_SETTLE_SECONDS, a thread puts the default back once it runs."""
        deadline = time.monotonic() + RESUME_SETTLE_SECONDS
        while not local_command_ran_since(session_id, started_ms):
            current = self.lookup(session_id)
            dialog = current is not None and current.waits_on_dialog
            if dialog or time.monotonic() >= deadline:
                why = "waits on a startup dialog" if dialog else f"showed no output within {RESUME_SETTLE_SECONDS} s"
                _watch_late(session_id, started_ms, saved, why)
                return
            time.sleep(RESUME_POLL_SECONDS)
        _wait_for_save(saved)

    def _resume(self, session: Session, prompt: str) -> list[str]:
        """The command that resumes the stopped `session` with `prompt`. One Cockpit removed from `claude agents` gets
        the options its job file held (removals.py); a listed one keeps its own."""
        if not session.removed_at:
            return ["claude", "--bg", "--resume", session.session_id, prompt]
        conn = db.connect(self.db_path)
        try:
            flags = removals.flags(conn, session.session_id)
        finally:
            conn.close()
        return ["claude", "--bg", "--resume", session.session_id, *flags, prompt]

    def _stop(self, session: Session) -> Session:
        """Stop the session's process and return it stopped. Claude keeps its conversation, so the resume
        that follows continues it."""
        if not session.cwd or not Path(session.cwd).is_dir():
            raise DeliveryError(
                f"The session's directory {session.cwd!r} no longer exists, so Cockpit could not resume the session"
                " there. It left the session running."
            )
        return self._halt(session, Path(session.cwd))

    def _halt(self, session: Session, cwd: Path) -> Session:
        """Run `claude stop` in `cwd` and wait until the session's process is gone; returns it stopped."""
        if parts.is_standing(session.session_id):
            raise DeliveryError(parts.standing().halt_refusal)
        if session.provider != "claude" and self.codex is not None:
            try:
                self.codex.stop(session.session_id)
            except CodexError as exc:
                raise DeliveryError(str(exc)) from exc
            # A thread Cockpit started stays in its registry, so this finds it; the fallback keeps a Session.
            return self.codex.lookup(session.session_id) or session
        _run_claude(self.run, config.account(session.account), ["claude", "stop", session.id], cwd, "claude stop")
        deadline = time.monotonic() + STOP_SETTLE_SECONDS
        while time.monotonic() < deadline:
            stopped = self.lookup(session.session_id)
            if stopped is not None and stopped.pid is None:
                time.sleep(STOP_GRACE_SECONDS)
                return stopped
            time.sleep(RESUME_POLL_SECONDS)
        raise DeliveryError(
            f"claude stop finished, but the session's process (pid {session.pid}) was still running after"
            f" {STOP_SETTLE_SECONDS} s. Cockpit did not resume the session."
        )

    def _wait_for_prompt(self, session_id: str, sent: str, since: str) -> None:
        """Return once the resumed session's process shows in the listing and its transcript holds the message
        `sent` (as `prefixed` writes it) in a prompt from `since` on (sessions.received); see RESUME_SETTLE_SECONDS.
        Raises `uncertain` when either has not shown within RESUME_SETTLE_SECONDS."""
        deadline = time.monotonic() + RESUME_SETTLE_SECONDS
        shown = False
        while time.monotonic() < deadline:
            if not shown:
                try:
                    session = self.lookup(session_id)
                except LookupFailed as exc:
                    log.warning("looking up session %s after a resume failed: %s", session_id, exc)
                    session = None
                except Exception:
                    log.exception("looking up session %s after a resume failed", session_id)
                    session = None
                shown = session is not None and session.pid is not None
            if shown and received(session_id, sent, since) is not None:
                return
            time.sleep(RESUME_POLL_SECONDS)
        if not shown:
            raise uncertain(
                f"Claude accepted the resume, but the session's process did not show within {RESUME_SETTLE_SECONDS} s"
            )
        raise uncertain(
            f"Claude accepted the resume and the session's process runs, but the message was not in its transcript"
            f" within {RESUME_SETTLE_SECONDS} s"
        )

    def _fork(self, message_id: int, parent_id: str, name: str, text: str) -> Sent:
        """Start a writable background session forked from session `parent_id` (SPEC MSG-11): `claude --bg --resume
        --fork-session` with `text` as its first prompt, in the parent's folder, on its account, model and effort.
        The parent runs on untouched. The fork's UUID is looked up in that account's list, as for a new session:
        `claude --bg` names its own and ignores `--session-id`. Message `message_id` records the model, effort and
        account the fork starts on as its `new_options`, so the wrong-model warning and `chosen_effort` count the
        fork as started on them, also for a parent Cockpit did not start."""
        parent = self.lookup(parent_id)
        if parent is None:
            raise DeliveryError(f"No Claude session {parent_id} on this machine to fork")
        if not parent.cwd or not Path(parent.cwd).is_dir():
            raise DeliveryError(f"The session's directory {parent.cwd!r} no longer exists, so Cockpit cannot fork it there")
        account = config.account(accounts.current_name(parent.account))
        if accounts.signed_out(account, datetime.now(UTC)):
            raise DeliveryError(f"The session runs on the {account.name} Claude account, which is signed out; sign it in first")
        args = ["claude", "--bg", "--resume", parent.session_id, "--fork-session", "--name", name]
        model = last_model(parent.session_id)
        args += [*(["--model", model] if model else []), *(["--effort", parent.effort] if parent.effort else [])]
        conn = db.connect(self.db_path)
        try:
            conn.execute("UPDATE messages SET new_options = ? WHERE id = ?",
                         (json.dumps({"model": model or None, "effort": parent.effort or None, "account": account.name}), message_id))
        finally:
            conn.close()
        self.trust(account, Path(parent.cwd))
        output = _run_claude(self.run, account, [*args, text], Path(parent.cwd), "claude --bg --resume --fork-session")
        log.info("forked session %s on the %s account", parent.session_id, account.name)
        return self._backgrounded(
            account, output, lambda short_id: f"forked session {parent.id} as {short_id} in {parent.cwd} on the {account.name} account"
        )

    def _start_new(self, message_id: int, cwd: Path, name: str, text: str, options: dict[str, str | None]) -> Sent:
        """Start a background session with the model, effort and account the user picked (`options`, SPEC
        SESSION-22), each left out for the default: NEW_SESSION_MODEL, NEW_SESSION_EFFORT and the account the picker
        names. The session stays on that account. Its UUID is looked up in that account's list. Message `message_id`
        records the model the session starts on, so the wrong-model warning judges the session by it also after the
        default changes (SPEC SESSION-20)."""
        account_name = options.get("account")
        if account_name:
            account = config.account(account_name)
            if accounts.retired(account):
                raise DeliveryError(f"the {account.name} Claude account you picked is retired; pick another")
            if not accounts.signed_in(account) or accounts.signed_out(account, datetime.now(UTC)):
                raise DeliveryError(f"the {account.name} Claude account you picked is signed out; sign it in or pick another")
            why = "you picked it"
        else:
            account, why = self.pick()
        model = options.get("model") or NEW_SESSION_MODEL
        effort = options.get("effort") or NEW_SESSION_EFFORT
        args = ["claude", "--bg", "--model", model, "--effort", effort, "--name", name, text]
        conn = db.connect(self.db_path)
        try:
            conn.execute("UPDATE messages SET new_options = ? WHERE id = ?",
                         (json.dumps({"effort": None, "account": None, **options, "model": model}), message_id))
        finally:
            conn.close()
        self.trust(account, cwd)
        output = _run_claude(self.run, account, args, cwd, "claude --bg")
        log.info("started a session on the %s account (%s, %s effort): %s", account.name, model, effort, why)
        return self._backgrounded(
            account, output,
            lambda short_id: (f"started background session {short_id} in {cwd} on the {account.name} account ({why}),"
                              f" {model} at {effort} effort"),
        )

    def _backgrounded(self, account: config.Account, output: str, started: Callable[[str], str]) -> Sent:
        """The session that `claude --bg` printed it started (`output`), found by its short id in `account`'s list;
        `started` says, given the short id, what started it. One not found in time comes back with no session id:
        its message is then sent but not linked to its item, except a takeover's, which fails (`_attach_takeover`)."""
        match = _BACKGROUNDED.search(output)
        if match is None:
            raise uncertain(f"claude --bg exited 0 but named no session: {output.strip()[-300:]}")
        short_id = match.group(1)
        what = started(short_id)
        problem = f"it is not in the {account.name} account's `claude agents`"
        deadline = time.monotonic() + NEW_SESSION_LOOKUP_SECONDS
        while True:
            try:
                uuid = self.short_id_to_uuid(account, short_id)
            except Exception as exc:
                log.exception("looking up the UUID of new session %s failed", short_id)
                problem = f"the lookup failed: {exc}"
                uuid = None
            if uuid is not None:
                return Sent("new", uuid, what)
            if time.monotonic() >= deadline:
                break
            time.sleep(NEW_SESSION_LOOKUP_PAUSE_SECONDS)
        log.error("new session %s started but its UUID was not found: %s", short_id, problem)
        return Sent(
            "new",
            None,
            f"{what}. Its UUID was not found within {NEW_SESSION_LOOKUP_SECONDS} s ({problem}), so the session"
            " is not linked to the item.",
        )


def file_line(found: dict[str, Any]) -> str:
    """A file's name, size and path for the session, such as "build-logs.zip (18.2 MB), at /path/build-logs.zip"."""
    size = found["size"]
    shown = f"{size / (1024 * 1024):.1f} MB" if size >= 1024 * 1024 else f"{max(1, round(size / 1024))} KB"
    return f"{found['name']} ({shown}), at {found['path']}"


def _new_item_session(conn: Any, item_id: int) -> list[str]:
    """What a new session for an item needs besides the user's words: which item it is, its links, images and files,
    and that it reaches the user through steps on that item."""
    item = db.row(conn.execute("SELECT key, title, links, fire_and_forget, project FROM items WHERE id = ?", (item_id,)).fetchone())
    images = [row["id"] for row in conn.execute("SELECT id FROM item_images WHERE item_id = ? ORDER BY id", (item_id,))]
    lines = ["", "---", f"Cockpit context: you are the session for item {item_id}, {item['title']} ({item['key']})."]  # ty: ignore[not-subscriptable]
    if item["links"]:  # ty: ignore[not-subscriptable]
        lines += ["", "Links: " + ", ".join(f"[{link['label']}]({link['url']})" for link in item["links"])]  # ty: ignore[not-subscriptable]
    if images:
        lines += ["", f"Images on this item: {', '.join(map(str, images))}. Read one with `cockpit image get ID --out FILE`."]
    # A file only messages the user set aside carry (taken back unsent, or a failure dismissed) stays off the list: the
    # user removed it or never sent it. A file Add put on a to-do with no session yet is on no message, and is listed.
    files = db.rows(conn.execute(
        f"SELECT {store.FILE_FIELDS} FROM item_files f WHERE item_id = ? AND NOT ("
        " EXISTS (SELECT 1 FROM messages m, json_each(m.files) j WHERE m.files != '[]' AND j.value = f.id)"
        " AND NOT EXISTS (SELECT 1 FROM messages m, json_each(m.files) j WHERE m.files != '[]' AND j.value = f.id"
        " AND (m.state != 'failed' OR m.dismissed_at IS NULL))"
        ") ORDER BY id",
        (item_id,),
    ))
    if files:
        lines += ["", "Files on this item: " + "; ".join(file_line(each) for each in files) + "."]
    lines += [
        "",
        (
            f"When you need {user_name()}, put a step on item {item_id} with `cockpit step put`. A step is a card"
            f" that asks {user_name()} to act; the sweeper ranks it in their queue."
        ),
    ]
    if not item["project"].strip():  # ty: ignore[not-subscriptable]
        # Every task is in a project (SPEC CONTROL-26): its session decides which, or that it needs a new one.
        lines += [
            "",
            (
                "Put this item in a project first: `cockpit project list` shows the projects, a few broad areas and"
                ' big bodies of work. Set the one it belongs to with `cockpit item put` and "project". Only work that'
                " starts a new broad area, or a big body of work that will span many tasks, gets a new project,"
                " created first with `cockpit project put`."
            ),
        ]
    if item["fire_and_forget"]:  # ty: ignore[not-subscriptable]
        lines += ["", *_fire_and_forget(item_id)]
    return lines


def _taking_over(conn, gone: str, item_id: int) -> list[str]:
    """What a new session taking item `item_id` over from session `gone` (SPEC MSG-20) is told, with the gone
    session's other open tasks, which move to it as well and may wait on it."""
    lines = [f"The session that worked on this task before, Claude session {gone}, is gone from this machine. You are a"
             " new session and take the task over from it."]
    others = [each for each in handovers.items(conn, gone) if each["id"] != item_id]
    if others:
        lines.append("Its other open tasks move to you too: "
                     + "; ".join(f"item {each['id']}, {each['title']} (key {each['key']})" for each in others)
                     + ". Check each for work that waits on you.")
    return lines


def _fire_and_forget(item_id: int) -> list[str]:
    """What a fire-and-forget to-do's session (SPEC CONTROL-24) does: the work to the end on its own, a step only for
    what blocks it, and the close itself."""
    user = user_name()
    return [
        (
            f"{user} added this as fire and forget: do the work to the end on your own. Make the choices it needs"
            " yourself, the simplest that fits, and test the result where it runs."
        ),
        (
            f"Put a step only when the work cannot go on without {user}: an open question only {user} can answer, an"
            " unforeseen issue that needs their decision, or an action only they may take. Put no early looks, no"
            " read steps and no finish step."
        ),
        (
            'When the work is done, close the item yourself: `cockpit item put` with "stage": "done" and a one-line'
            f' "note" saying what was done and where it is (key todo-{item_id}). {user} sees only that line, on their'
            " next step. Close every other open step of yours on it first."
        ),
    ]


def _forked(message: dict) -> list[str]:
    """What a fork (SPEC MSG-11) needs to know besides its item: it is not the session whose conversation it carries,
    which goes on with its own work, and it shares that session's folder."""
    return [
        "",
        (
            f"You are a fork: a new session started just now from the conversation of session {message['fork_of']}."
            f" {user_name()} started this new line of work from it with the message above. That session goes on with"
            " its own work, items and steps; leave them to it. Put your steps on your own item, named above, and give"
            " it a title of your own with `cockpit item put`."
        ),
        (
            f"You work in the same folder as that session, {message['new_cwd']}. Before you change files there, make a"
            " worktree of your own, so the two sessions' changes stay apart."
        ),
    ]


def _after_send(conn, message: dict, started: bool, new_session_id: str | None) -> None:
    """The user writing about an item means they worked on it. A message that `started` a new session uses up the
    item's picks from Add (SPEC SESSION-22), also when its UUID was not found; the session joins the item first in
    line once its UUID is known (`new_session_id`)."""
    item = db.row(conn.execute("SELECT sessions FROM items WHERE id = ?", (message["item_id"],)).fetchone())
    if item is None:
        return
    now = db.now_iso()
    if message["author"] == "user":
        conn.execute("UPDATE items SET touched_at = ? WHERE id = ?", (now, message["item_id"]))
    if started:
        conn.execute("UPDATE items SET start_options = NULL WHERE id = ?", (message["item_id"],))
    if new_session_id and new_session_id not in item["sessions"]:
        conn.execute(
            "UPDATE items SET sessions = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (json.dumps([new_session_id, *item["sessions"]]), now, message["author"], message["item_id"]),
        )


def _older_waits(conn, message: dict) -> bool:
    """An older prompt to the same session is still queued, after `_claim_waiting` took the user's ones it could: it
    goes alone or waits for Take back, and its own worker may not have run yet (another send held the session's lock,
    and the newer message's worker took it first). Later prompts go after it. An Ask's question and answer is no such
    prompt: it waits for the turn to end however long it runs, goes with the user's next message, and takes its place
    by when it was asked (`_in_order`)."""
    # The handover context precedes messages transferred from Claude, including older automatic prompts.
    if conn.execute("SELECT 1 FROM session_handovers WHERE message_id = ?", (message["id"],)).fetchone():
        return False
    return (
        conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? AND id < ? AND state = 'queued' AND as_prompt = 1"
            " AND id NOT IN (SELECT sent_message_id FROM side_chats WHERE sent_message_id IS NOT NULL)",
            (message["session_id"], message["id"]),
        ).fetchone()
        is not None
    )


def _ask_answering(conn, session_id: str | None) -> bool:
    """A copy of the session still answers an Ask (SPEC MSG-11): the user's messages to the session wait for the
    answer, so it reaches the session with them."""
    return session_id is not None and conn.execute(
        "SELECT 1 FROM side_chats WHERE session_id = ? AND state = 'asking'", (session_id,)
    ).fetchone() is not None


def _holds_asks(session: Session | None) -> bool:
    """An Ask's question and answer alone do not cut the session's turn short, background work included (SPEC
    MSG-11). They go once its turn is over, also when it ended on a question for the user, whose step stays open
    (`questions._only_asks_since`), or with the user's next message."""
    return session is not None and session.alive and not session.turn_over


def _in_order(conn, batch: list[dict]) -> list[dict]:
    """Messages that go in one prompt, oldest first, an Ask's question and answer placed where it was asked, right
    after the newest message then (`after_message_id`): a reply the user sent while the copy answered comes after the
    question it builds on."""
    asks = {
        row["sent_message_id"]: (row["after_message_id"], 1, row["id"]) for row in conn.execute(
            f"SELECT id, sent_message_id, after_message_id FROM side_chats WHERE sent_message_id IN ({','.join('?' * len(batch))})",
            [each["id"] for each in batch],
        )
    }
    return sorted(batch, key=lambda each: asks.get(each["id"], (each["id"], 0, 0)))


def _claim_waiting(conn, message: dict) -> list[dict]:
    """The user's other queued messages to the same session, claimed to go in one prompt with this one (SPEC MSG-7),
    also one whose own worker has not run yet: that worker then finds it claimed. Cockpit's own and the agents' prompts
    go alone, and so does a hand-off held for Take back: the claim stops at the first of them, so no message overtakes
    it (`_older_waits` then holds this one if it is later)."""
    if (message["author"] != "user" or not message["as_prompt"] or message["session_id"] is None
            or message["provider"] is not None or message["new_options"] is not None
            or message.get("handover_context") is not None):
        return []
    claimed: list[dict] = []
    # One transaction: a failure part way claims none of them.
    with db.transaction(conn):
        rows = [
            dict(row) for row in conn.execute(
                "SELECT id, author, take_back_until, provider, new_options FROM messages WHERE session_id = ? AND id != ? AND as_prompt = 1"
                " AND state = 'queued'",
                (message["session_id"], message["id"]),
            )
        ]
        # In the prompt's order, so an Ask's answer that came in later but was asked earlier goes too.
        for row in _in_order(conn, rows) if rows else []:
            if row["author"] != "user" or row["take_back_until"] is not None or row["provider"] is not None or row["new_options"] is not None:
                break
            if conn.execute("UPDATE messages SET state = 'sending' WHERE id = ? AND state = 'queued'", (row["id"],)).rowcount:
                # Read once claimed, so a follow-up (MSG-10) joined before the claim goes with it.
                waiting = db.row(conn.execute("SELECT * FROM messages WHERE id = ?", (row["id"],)).fetchone())
                if waiting is not None:
                    claimed.append(waiting)
    return claimed


def compose_batch(conn, batch: list[dict]) -> str:
    """One prompt for messages that waited for the same turn: each with its sender line and step, oldest first."""
    texts = [compose(conn, message) for message in batch]
    if len(texts) > 1:
        texts.append(
            f"These {len(texts)} messages from {user_name()} waited for your turn to end. They come together, oldest"
            " first. Act on each of them."
        )
    return COCKPIT_BATCH_SEPARATOR.join(texts)


def _together(ids: list[int], message_id: int) -> str:
    others = [str(each) for each in ids if each != message_id]
    if not others:
        return ""
    named = others[0] if len(others) == 1 else ", ".join(others[:-1]) + " and " + others[-1]
    return f"; message{'s' if len(others) > 1 else ''} {named} went in the same prompt"


def waited_out(conn, message: dict, now: datetime) -> bool:
    """The message waited WAIT_LIMIT for its session's turn to end (SPEC MSG-7), counted from when it came to
    the front: the later of when it started waiting and when the message of the user's before it reached the
    session, whose turn on that one is left to run. An Ask's question and answer (SPEC MSG-11) never wait out:
    they wait for the turn to end however long it runs."""
    if message["waits_since"] is None or from_ask(conn, message["id"]):
        return False
    before = conn.execute(
        "SELECT MAX(sent_at) FROM messages WHERE session_id = ? AND id < ? AND as_prompt = 1 AND state = 'sent'",
        (message["session_id"], message["id"]),
    ).fetchone()[0]
    front = max(message["waits_since"], before or "")
    return now - datetime.fromisoformat(front) >= WAIT_LIMIT


def background_only(session: Session) -> bool:
    """A live session whose turn is over while background work it started runs on (SPEC MSG-7): a command such
    as a CI watch, or a scheduled prompt. Stopping it ends that work, and waiting gains nothing, since the work
    would end at the stop after WAIT_LIMIT all the same. A running subagent would lose its work, so a session
    with one waits."""
    return session.provider == "claude" and session.alive and not session.runs_subagent and turn_ended(session.session_id)


def waiting_due(conn, listed: list[Session], now: datetime) -> list[int]:
    """The waiting messages to send now (SPEC MSG-3, MSG-7): per session the oldest prompt, which takes the user's
    others along, else the oldest agent message. They go once the session's turn is over (with or without background
    work running on, but no subagent), its turn ended on a question for the user, it stopped, it left the listing
    (the delivery then fails and says so), or
    one of its messages waited WAIT_LIMIT (an Ask's question and answer waits behind none, `waited_out`). None goes
    while a copy of the session answers an Ask, and an Ask's question and answer alone stop no session
    (`_holds_asks`, SPEC MSG-11)."""
    sessions = {session.session_id: session for session in listed}
    waiting: dict[str, list[dict]] = {}
    for row in conn.execute(
        "SELECT id, session_id, waits_since FROM messages WHERE state = 'queued' AND waits_since IS NOT NULL"
        " ORDER BY as_prompt DESC, id"
    ):
        waiting.setdefault(row["session_id"], []).append(dict(row))
    due: list[int] = []
    for session_id, rows in waiting.items():
        session = sessions.get(session_id)
        if _ask_answering(conn, session_id):
            continue
        asks_only = all(from_ask(conn, row["id"]) for row in rows)
        if asks_only and _holds_asks(session):
            continue
        if (
            session is None
            or not session.alive
            or session.turn_over
            or session.asks_user
            or background_only(session)
            or any(waited_out(conn, row, now) for row in rows)
        ):
            # While the turn runs, an Ask's question and answer would not go alone: the first other message goes.
            first = next(row for row in rows if not (_holds_asks(session) and from_ask(conn, row["id"])))
            due.append(first["id"])
    return due


def waiting_due_off_claude(conn, listed: list[Session], now: datetime) -> list[int]:
    """`waiting_due` for Codex and ACP sessions alone, whose listing is their own: while a Claude account's listing
    fails, their waiting messages still go once their turn is over. `listed` is the whole listing; a Claude
    session's message waits, as it may run on the failed account."""
    off_claude = {row[0] for row in conn.execute("SELECT session_id FROM codex_threads UNION SELECT session_id FROM acp_sessions")}
    session_of = dict(conn.execute("SELECT id, session_id FROM messages WHERE state = 'queued' AND waits_since IS NOT NULL").fetchall())
    due = waiting_due(conn, [session for session in listed if session.provider != "claude"], now)
    # A message queued between the two reads is not in `session_of` yet: it waits for the next pass.
    return [message_id for message_id in due if session_of.get(message_id) in off_claude]


def starts_work(message: dict, session: Session | None) -> bool:
    """The delivery of `message` puts one more session to work (SPEC SESSION-23): it starts a session, or reaches
    one (`session`, None for a new one) that does not work now. The sweeper's session takes no place, as
    `store.working_sessions` counts none for it. A session that is gone starts none: the delivery fails."""
    if message["session_id"] is None:
        return message["new_name"] not in SWEEP_SESSION_NAMES
    return session is not None and not session.working_now and session.name not in SWEEP_SESSION_NAMES


def may_wait(conn, message: dict) -> bool:
    """Whether the message waits for a place while WORKING_LIMIT sessions work (SPEC SESSION-23). The work agents and
    Cockpit start by themselves waits: an agent's message, a wake-up, a scheduled run, whoever set the schedule. What
    the user does goes at once: a message, an answer or a hand-off, the prompt Cockpit sends on one, and the result
    of a command they ran or a permission they answered. So does every message to a standing session."""
    if message["session_id"] is not None and parts.is_standing(message["session_id"]):
        return False
    if conn.execute("SELECT 1 FROM schedules WHERE last_message_id = ?", (message["id"],)).fetchone() is not None:
        return True
    if message["author"] == "user" or message["as_prompt"] or message["hands_off"]:
        return False
    return conn.execute(
        "SELECT 1 FROM command_runs WHERE result_message_id = ?1"
        " UNION ALL SELECT 1 FROM permission_requests WHERE message_id = ?1",
        (message["id"],),
    ).fetchone() is None


def held_ahead(conn, message: dict) -> int:
    """How many messages wait for a place ahead of `message`: all of them for one that has not waited yet, and the
    ones that wait longer for one that has. A free place is theirs first."""
    if message["capacity_since"] is None:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE state = 'queued' AND capacity_since IS NOT NULL").fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM messages WHERE state = 'queued' AND capacity_since IS NOT NULL"
        " AND (capacity_since < ?1 OR (capacity_since = ?1 AND id < ?2))",
        (message["capacity_since"], message["id"]),
    ).fetchone()[0]


def take_back_due(conn, now: datetime) -> list[int]:
    """Hand-offs whose wait for Take back reached its limit without the page releasing them (SPEC MSG-8): the
    page closed while its notice with Take back showed. Released here, to send now, unless the user's hold
    started the wait again since this read (SPEC MSG-10). A released hand-off waits for its turn from then on
    (`store.release_message`)."""
    due = [
        (row["id"], row["take_back_until"])
        for row in conn.execute(
            "SELECT id, take_back_until FROM messages WHERE state = 'queued' AND take_back_until IS NOT NULL ORDER BY id"
        )
        if datetime.fromisoformat(row["take_back_until"]) <= now
    ]
    return [
        message_id for message_id, until in due
        if conn.execute(
            "UPDATE messages SET take_back_until = NULL, waits_since = COALESCE(waits_since, ?)"
            " WHERE id = ? AND state = 'queued' AND take_back_until = ?",
            (db.now_iso(), message_id, until),
        ).rowcount == 1
    ]


def archives_due(conn, listed: list[Session], now: datetime) -> list[int]:
    """The user's archives whose session Cockpit stops now (SPEC SESSION-4): the session's turn on Cockpit's
    message is over. Records the archives that end otherwise: the session stopped by itself, the message
    did not reach it, or it still works ARCHIVE_WAIT_LIMIT after the message reached it."""
    sessions = {session.session_id: session for session in listed}
    due: list[int] = []
    for archive in db.rows(
        conn.execute(
            "SELECT a.id, a.session_id, m.state, m.detail, m.sent_at FROM session_archives a"
            f" JOIN messages m ON m.id = a.message_id WHERE {ARCHIVE_PENDING} AND m.state IN ('sent', 'failed')"
        ).fetchall()
    ):
        session = sessions.get(archive["session_id"])
        if archive["state"] == "failed":
            end_archive(conn, archive["id"], f"Cockpit's message did not reach the session: {archive['detail']}")
        elif session is None or not session.alive:
            end_archive(conn, archive["id"], "")
        elif session.turn_over and datetime.fromisoformat(session.updated_at) > datetime.fromisoformat(archive["sent_at"]):
            due.append(archive["id"])
        elif now - datetime.fromisoformat(archive["sent_at"]) >= ARCHIVE_WAIT_LIMIT:
            end_archive(
                conn, archive["id"],
                f"the session still worked {ARCHIVE_WAIT_LIMIT.seconds // 3600} h after Cockpit's message reached it,"
                " so Cockpit left it running",
            )
    return due


def idle_stop_after(meminfo: str) -> timedelta:
    """How long a session waits idle before Cockpit stops it, from the text of /proc/meminfo."""
    kilobytes = {line.split(":")[0]: int(line.split()[1]) for line in meminfo.splitlines() if line.strip()}
    if kilobytes["MemAvailable"] < LOW_MEMORY_SHARE * kilobytes["MemTotal"]:
        return IDLE_STOP_AFTER_LOW_MEMORY
    return IDLE_STOP_AFTER


def idle_stop(conn, session: Session, now: datetime, after: timedelta) -> str | None:
    """Why Cockpit stops `session` now, idle `after` (idle_stop_after) with its turn over and nothing running or
    waiting in it, or idle BACKGROUND_WORK_LIMIT with background work still listed; None while it is not due."""
    if not session.turn_over or not session.job_state or not session.updated_at:
        return None
    idle = now - datetime.fromisoformat(session.updated_at)
    if idle < after or stop_refusal(conn, session) is not None:
        return None
    if session.in_flight:
        if idle < BACKGROUND_WORK_LIMIT:
            return None
        work = ", ".join(dict.fromkeys(IN_FLIGHT_WORDS.get(kind, kind) for kind in session.in_flight))
        return (
            f"idle for {int(idle.total_seconds() // 3600)} hours with {work} still listed: the"
            f" {BACKGROUND_WORK_LIMIT.seconds // 3600}-hour limit for background work"
        )
    if after < IDLE_STOP_AFTER:
        minutes = int(idle.total_seconds() // 60)
        return f"idle for {minutes} minutes with nothing running or waiting in it, while the host is low on memory"
    hours = int(idle.total_seconds() // 3600)
    return f"idle for {hours} hour{'s' if hours > 1 else ''} with nothing running or waiting in it"


def stops_due(conn, listed: list[Session], now: datetime, after: timedelta) -> list[str]:
    """The sessions Cockpit stops now as idle (idle_stop); Deliverer.close_idle judges each again before the stop."""
    return [session.session_id for session in listed if idle_stop(conn, session, now, after) is not None]


def mark_interrupted(conn) -> int:
    """At start: messages left mid-delivery by a restart are failed, never resent blindly. A message that
    waits for a session's turn, for Take back or for a place among the working sessions keeps waiting: nothing of it
    reached Claude. Each failure is recorded as any other, so it wakes the sweeper (SPEC MSG-5)."""
    with db.transaction(conn):
        interrupted = db.rows(conn.execute(
            "SELECT * FROM messages WHERE state = 'sending'"
            " OR (state = 'queued' AND waits_since IS NULL AND take_back_until IS NULL AND capacity_since IS NULL)"
        ).fetchall())
        for each in interrupted:
            detail = (
                "Delivery uncertain: Cockpit restarted while sending. Check the session before retrying."
                if each["state"] == "sending" else "Cockpit restarted before sending this message."
            )
            conn.execute("UPDATE messages SET state = 'failed', detail = ? WHERE id = ?", (detail, each["id"]))
            patterns.record(
                conn, "message.failed", each["author"], each["item_id"], each["step_id"], None,
                {"message_id": each["id"], "detail": detail},
            )
    return len(interrupted)
