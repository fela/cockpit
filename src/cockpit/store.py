"""Cockpit's rules on top of the tables: upserts, the user's controls, goals, images, pages, messages, sweeps, and the page state."""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import escape as html_escape
from pathlib import Path
from typing import Any

from cockpit import (
    accounts,
    auth,
    config,
    db,
    github,
    history,
    page_blobs,
    parts,
    patterns,
    projects,
    rank,
    spend,
    stages,
)
from cockpit.config import user_name
from cockpit.failures import failure_reason
from cockpit.render import (
    NO_REFS,
    Refs,
    markdown_html,
    markdown_inline_html,
    mentions_html,
    step_figures,
    step_markdown_html,
)
from cockpit.sessions import Session, as_dict, last_message, one_line, prefixed, received, skills_loaded

log = logging.getLogger(__name__)

# A sweep that has written nothing for this long counts as abandoned.
SWEEP_SILENT_MINUTES = 20
# A launched sweep session has this long to call `cockpit sweep start`.
CHECK_IN_MINUTES = 10
RECENT_MESSAGES = 30
DONE_RECENT_DAYS = 7
CLOSED_RECENT_HOURS = 24
# The sweep checks the archives the user made in this window (SPEC SESSION-4).
ARCHIVE_CHECK_HOURS = 48
SESSION_RECENT_HOURS = 24
# An item's title is at most this long; one the user adds takes the first line of the user's text, clipped.
TITLE_CHARS = 300
# The user's Add takes text up to ADD_MAX_CHARS. Past ADD_SUMMARY_CHARS the summary keeps the start and the
# whole text goes on the item as a page, which the session reads (SPEC CONTROL-8).
ADD_MAX_CHARS = 1_000_000
ADD_SUMMARY_CHARS = 2000
# The priorities from lowest to highest: lowering an item's priority sets it aside (`upsert_item`).
PRIORITY_ORDER = ("low", "normal", "high", "urgent")
# The priority a to-do takes from the user's own words in Add (SPEC RANK-17): a sentence or clause of its own that
# says it, such as "High priority." or "This is urgent: …", not a mention inside other words ("why high priority
# steps wait", "not urgent"). A line break inside a sentence is a space. The first that matches wins.
ADD_CLAUSE_BREAK = re.compile(r"[.!?:;]|\n[ \t]*\n")
ADD_PRIORITY_WORDS = tuple(
    (name, re.compile(rf"(?:(?:this is|it['’]?s|very) )*(?:{words})", re.IGNORECASE))
    for name, words in (("urgent", r"urgent|asap"), ("high", r"high[- ]?prio(?:rity)?"), ("low", r"low[- ]?prio(?:rity)?"))
)
ADD_PAGE_TITLE = "Your whole text"
# An agent's title says in 3 to 4 words what the item is about ("Fix recurring reminders"); it heads the item's
# step, whose ask is the decision's question (SPEC SESSION-3). Cockpit's own items and the user's keep theirs.
AGENT_TITLE_WORDS = 5
AGENT_TITLE_CHARS = 40
# Cockpit's own work is the items whose project is this; the page tags each of them and their steps Cockpit (SPEC
# UI-43). A put stores the other spellings sessions use, and the tool's old name, as this one: any case, with any
# whitespace around it (the migration trims the same characters).
COCKPIT_PROJECT = "cockpit"
COCKPIT_PROJECT_SPELLINGS = frozenset({"cockpit", "desk"})
# Images the user attaches to an item: at most this many per item, each at most this big.
ITEM_IMAGES_MAX = 10
IMAGE_MAX_BYTES = 10 * 1024 * 1024
# The image types an item takes, each with a test of the file's first bytes.
# Cockpit serves the bytes back under the stored type, so they must be that type;
# SVG is not among them, since it can carry script.
IMAGE_TYPES: dict[str, Callable[[bytes], bool]] = {
    "image/png": lambda content: content.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": lambda content: content.startswith(b"\xff\xd8\xff"),
    "image/gif": lambda content: content.startswith((b"GIF87a", b"GIF89a")),
    "image/webp": lambda content: content[:4] == b"RIFF" and content[8:12] == b"WEBP",
}
IMAGE_FIELDS = "id, item_id, content_type, size, created_at, added_by"
# Files of any kind the user sends with a message (SPEC MSG-18), such as a zip of logs: each at most this
# big, and at most this many on one message. The bytes stay on disk in Cockpit's data folder, for the session to
# read there; the database keeps only what they are and where.
FILE_MAX_BYTES = 100 * 1024 * 1024
MESSAGE_FILES_MAX = 10
FILE_FIELDS = "id, item_id, name, size, content_type, path, created_at, added_by"
FILE_NAME_MAX = 200
# HTML pages sessions share on an item (SPEC API-3): at most this many per item, each at most this big.
ITEM_PAGES_MAX = 10
PAGE_MAX_BYTES = 10 * 1024 * 1024
PAGE_FIELDS = "id, item_id, title, size, created_at, updated_at, revision, added_by, public_token, access"
# Who can open a page at its link (SPEC API-8): only the user, the people on its list once signed in, or anyone.
PAGE_ACCESS = ("me", "people", "anyone")
PAGE_PEOPLE_MAX = 50
PAGE_PERSON = re.compile(r"[^@\s,;<>\"']{1,64}@[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63}){1,8}")
NEW_SESSION_NAME_CHARS = 60
# The sweeper's session has this name (sweeper.py starts it); the page and the sweep leave it out of the work.
SWEEP_SESSION_NAME = "Cockpit sweep"
# Sweep sessions from before the rename from Desk keep their old name.
SWEEP_SESSION_NAMES = frozenset({SWEEP_SESSION_NAME, "Desk sweep"})
# At most this many sessions work at once (SPEC SESSION-23): a working session with its tests and browsers uses
# several hundred MB of memory. A delivery that would start another session's work waits for a place.
WORKING_LIMIT = 10
# Who wrote a message the sweeper sent: a task it started has this as its first message's author.
AGENT_SWEEP = "agent:sweep"
# Item fields that are the user's judgement. Once the user sets one on the page, agent
# upserts leave it alone and report it in `kept`. Stage, summary and the rest
# are facts the sweep reads from the sources, so agents keep updating them;
# only an item the user added keeps its summary, the user's own words (add_item).
USER_ITEM_FIELDS = frozenset({"priority", "goal_id", "blocks", "archived"})
# Step actions only the user may take; agents may close (done, dismiss), withdraw,
# yield a place to a stronger step, or return a step the user handed them.
USER_ACTIONS = frozenset({"reopen", "snooze", "take"})
AGENT_ACTIONS = frozenset({"done", "dismiss", "withdraw", "yield", "return"})
# The step the user is on is the step whose timer runs (SPEC NEXT-16): what an agent does to it waits until the
# timer stops (`release_held`).
HELD_ACTIONS = frozenset({"done", "dismiss", "withdraw", "yield"})
# The fields the user reads on a step; a put that carries one records a check.
STEP_TEXT_FIELDS = frozenset(
    {"ask", "why", "body", "details", "draft", "answers", "command", "permission", "closes", "reply_hint", "core_links"}
)
# What a step reverts to when an agent puts a withdrawn step again.
STEP_DEFAULTS: dict[str, Any] = {
    "session_id": None,
    "why": "",
    "body": "",
    "details": [],
    "draft": "",
    "reply_hint": "",
    "score": 50,
    "reasons": [],
    "size": None,
    "progress": None,
    "answers": [],
    "command": None,
    "permission": None,
    "closes": None,
    "core_links": [],
    "early": False,
    "needs_mic": False,
    "expires_at": None,
    "signin": None,
}
# One-click buttons (SPEC NEXT-21, NEXT-18): at most four answers of one short
# line each (`{text, closes}`; one that closes completes the item, SPEC CONTROL-15), and a command of at most this many characters.
ANSWERS_MAX = 4
ANSWER_CHARS = 80
# The links a step is about, shown as chips above its answers: at most three, each `{label, url}` with a label of at
# most this many characters, so a row of them fits a phone.
CORE_LINKS_MAX = 3
CORE_LINK_CHARS = 40
# A step whose need starts with one of these asks the user to let the session act, so it offers that action as an
# answer ("Merge it") that is not a closing one (SPEC NEXT-21): without it the user cannot tell which press merges.
ACTION_NEED = re.compile(r"(?:merge|approve)\b")
# A merge step stays with its session after the merge, which follows the change through dev, staging and prod and
# checks it runs, so none of its answers closes the item; "I merged it on GitHub" hands it off.
MERGE_NEED = re.compile(r"merge\b")
# An answer that keeps the task open and starts with "Done" stands beside Task done as a second key that says done,
# and the user cannot tell which one ends the task (SPEC NEXT-59).
DONE_ANSWER = re.compile(r"\W*(?:all\s+)?done\b", re.IGNORECASE)
# A move Cockpit recommends (moves.py, SPEC SESSION-18). Only Cockpit sets its answers, whose `action` the page
# carries out itself.
MOVE_NEED = re.compile(r"^move:(?P<session_id>[0-9a-f-]{36}):(?P<account>[a-z]+):")
COMMAND_CHARS = 2000
# A command comes with what it does, part by part, in plain words, shown above it (SPEC NEXT-40): the user reads
# that before pressing Run rather than the shell.
COMMAND_EXPLAIN_CHARS = 1200
# An agent's message may not carry a line that reads like one of Cockpit's sender headers (sessions.prefixed):
# the user's or an agent's, under Cockpit's old name Desk included (sessions with the old skill still trust
# that one), or Cockpit's own.
FORGED_HEADER = re.compile(r"(?im)^[^\w\n]*message from (?:.*?\bvia (?:cockpit|desk)\b|cockpit itself\b)")


def defused(text: str) -> str:
    """Agent-written text with each line that looks like a sender header marked, so it cannot pass for one where
    Cockpit forwards it inside a message: a command's output, a step's ask and body."""
    return FORGED_HEADER.sub(lambda match: "[quoted] " + match.group(), text)


# Open steps the queue can show: not closed, not withdrawn.
OPEN = "s.status = 'open' AND s.withdrawn_at IS NULL"
# A step whose agent close or withdraw waits for the user's timer to stop (`_hold`). It is as good as closed, so
# the checks that look for open steps leave it out. Steps are `s`.
HELD_CLOSE = (
    "EXISTS (SELECT 1 FROM held_changes h WHERE h.step_id = s.id AND h.kind = 'step_action'"
    " AND json_extract(h.data, '$.action') IN ('done', 'dismiss', 'withdraw'))"
)
# A message that started a new session for an item whose UUID Cockpit did not find
# (delivery.NEW_SESSION_LOOKUP_SECONDS), so the item is not linked to it. Messages are `m`.
UNLINKED_NEW = "m.via = 'new' AND m.state = 'sent' AND m.session_id IS NULL AND m.item_id IS NOT NULL"
# A message starting a new session for an item that may still start it: waiting or on its way, or failed with
# "Delivery uncertain" and not set aside, so the session may have started (SPEC MSG-5). Messages are `m`.
STARTING_NEW = (
    "m.new_cwd IS NOT NULL AND m.item_id IS NOT NULL AND (m.state IN ('queued', 'sending')"
    " OR (m.state = 'failed' AND m.dismissed_at IS NULL AND m.detail LIKE 'Delivery uncertain%'))"
)
# An open item the user added with Add whose session did not start: not done, no session, no
# open step, no one it waits on, and no session Cockpit started or may be starting for it
# without linking it, which would otherwise get a second one. Add starts a session for each
# to-do (SPEC CONTROL-8), so this lists only starts that failed; the sweeper starts
# those. Items are `i`.
UNTRIAGED = (
    "i.todo = 1 AND i.archived = 0 AND i.stage IS NOT 'done'"
    " AND json_array_length(i.sessions) = 0 AND json_array_length(i.waiting_on) = 0"
    f" AND NOT EXISTS (SELECT 1 FROM steps s WHERE s.item_id = i.id AND {OPEN})"
    f" AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.item_id = i.id AND (({UNLINKED_NEW}) OR ({STARTING_NEW})))"
)
# Feedback on a part of the spec, of a skill or of the page names it with one of these.
FEEDBACK_TARGET_PREFIXES = ("spec:", "skill:", "page:")
# The user sees at most this many steps. Further ready steps wait as "ready next",
# and the strongest by rank takes a place as soon as one frees.
QUEUE_LIMIT = 4
# The most time the user adds to an item at once (SPEC TRACK-7): a day, well past any session the timers missed.
ADD_LIMIT = 24 * 3600
# A timer this long without activity is one a page missed: its stop comes within minutes (SPEC TRACK-5; app.js
# ASK_WITHIN_MS, after which a return asks nothing).
AWAY_RETURN_LIMIT = 3600
# The user reads a step cold and often stops at the ask, so the ask and why stay short
# and the body holds only what the user needs to act, the rest going in details (SPEC NEXT-3); all three keep commit
# hashes and session ids out; those belong in its details. Limits count the
# visible text: link labels count, URLs do not. Quoted lines (`>`) are another
# person's words, such as the Slack message a reply answers, shown in full
# (SPEC NEXT-24): they count toward no limit and may hold ids.
TEXT_LIMITS = {"ask": 120, "why": 160, "body": 900, "reply_hint": 80}
# The words a body may hold, so the user reads every card in full (SPEC NEXT-3). Words count the visible text as
# above, and quoted lines count too, apart from a reply step's quote of the message it answers (SPEC NEXT-24).
BODY_WORDS = 80
# Collapsed sections a step may carry, and the visible characters in each, counted as
# above: few and short enough that the user can read the whole step (SPEC NEXT-3).
DETAILS_LIMIT = 3
DETAIL_CHARS = 2500
# The step on which Cockpit shows the whole morning briefing, so the user reads and comments on all of it on one card
# (SPEC VIEW-31; briefing.py caps its length): Cockpit's own put of it skips the body's character and word limits.
WHOLE_BODY_NEED = "read:briefing"
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
BARE_URL = re.compile(r"https?://\S+", re.IGNORECASE)
# The web links written in a text, for an item's `mentioned_links`: a markdown link or image to an http(s) address,
# and a bare address, after code (fenced or inline) is taken out. A bare address loses the punctuation and markup
# that follow it in prose (`see https://x.`, `**https://x**`, `(https://x)`).
CODE_SPAN = re.compile(r"(?s)```.*?(?:```|$)|~~~.*?(?:~~~|$)|``[^\n]*?``|`[^`\n]*`")
# The address may hold pairs of round brackets, as a Wikipedia title does.
LINKED_URL = re.compile(r"!?\[([^\]]*)\]\(\s*(https?://(?:[^()\s]|\([^()\s]*\))+)[^)]*\)", re.IGNORECASE)
BARE_WEB_URL = re.compile(r"https?://[^\s<>`]+", re.IGNORECASE)
URL_TRAILER = ".,;:!?*_'\""
HEX_ID = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
QUOTED_LINE = re.compile(r"(?m)^ {0,3}>.*\n?")
QUOTE_MARK = re.compile(r"(?m)^ {0,3}>")
# Text the user posts under their own name opens with a line naming the agent that wrote it. That line belongs only
# in a step's draft; card text the user reads on Cockpit opens with its content (SPEC NEXT-62).
ATTRIBUTION_LINE = re.compile(r"^[\W_]*(?:\[[^\]]*\][\W_]*)?written (?:and posted )?by .+ on .+ behalf", re.IGNORECASE)


class Conflict(Exception):
    """The request clashes with the current state (HTTP 409)."""


class NotFound(Exception):
    """The row does not exist (HTTP 404)."""


class Invalid(Exception):
    """The request is well-formed but cannot be carried out (HTTP 400)."""


class Forbidden(Exception):
    """This caller may not do this (HTTP 403)."""


class TooLarge(Exception):
    """The request body is over its limit (HTTP 413)."""


# The address a connector's sign-in page sends the browser to after the user approves (connector_signin.py):
# what a sign-in step's message box refuses, since it holds a code that signs the account in.
SIGNIN_CALLBACK = re.compile(r"https?://(localhost|127\.0\.0\.1)(:\d+)?/callback\?\S*\bcode=", re.IGNORECASE)


ITEM_JSON = ("waiting_on", "sessions", "links", "user_fields")
STEP_JSON = ("details", "reasons", "answers", "command", "permission", "closes", "core_links", "signin")


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _encode(fields: dict[str, Any], json_columns: tuple[str, ...]) -> dict[str, Any]:
    encoded = {}
    for name, value in fields.items():
        if name in json_columns:
            encoded[name] = json.dumps(value)
        elif isinstance(value, bool):
            encoded[name] = int(value)
        else:
            encoded[name] = value
    return encoded


def get_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    item = db.row(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
    if item is None:
        raise NotFound(f"item {item_id} does not exist")
    return item


def get_step(conn: sqlite3.Connection, step_id: int) -> dict[str, Any]:
    step = db.row(conn.execute("SELECT * FROM steps WHERE id = ?", (step_id,)).fetchone())
    if step is None:
        raise NotFound(f"step {step_id} does not exist")
    return step


def other_open_steps(conn: sqlite3.Connection, session_id: str, step_id: int) -> int:
    """How many steps besides this one on the user's page target the session, by their own session or by
    their item's first one, as `target_session` picks."""
    return conn.execute(
        "SELECT COUNT(*) FROM steps s JOIN items i ON i.id = s.item_id"
        f" WHERE {OPEN} AND i.archived = 0 AND s.id != ?"
        " AND COALESCE(s.session_id, json_extract(i.sessions, '$[0]')) = ?",
        (step_id, session_id),
    ).fetchone()[0]


def close_refusal(conn: sqlite3.Connection, session: Session) -> str | None:
    """Why Cockpit keeps a session when the sweeper closes it (delivery.Deliverer.close), or None. A turn under way, a dialog,
    a subagent, an open step or a message on its way means a live session is not done; background commands and
    scheduled prompts end with the stop, and the sweeper weighs them when it judges. A stopped session with an open
    step is not done either: closing it would keep the usage limit's reset from waking it (limits.ended_on_purpose)."""
    if parts.is_standing(session.session_id):
        return parts.standing().keeps
    refusal = stop_refusal(conn, session) if session.alive else None
    if refusal is not None:
        return refusal
    steps = other_open_steps(conn, session.session_id, 0)
    if steps:
        return f"{steps} open step{'s' if steps > 1 else ''} on Cockpit go{'' if steps > 1 else 'es'} to it"
    return None


def working_sessions(sessions: list[Session]) -> list[Session]:
    """The sessions doing work now: a turn under way, not idle with only a background task left, and not the
    sweeper. The page counts them, and Cockpit lets WORKING_LIMIT of them work at once (SPEC SESSION-23)."""
    return [session for session in sessions if session.working_now and session.name not in SWEEP_SESSION_NAMES]


def wake_waits_for_place(conn: sqlite3.Connection, item_id: int) -> bool:
    """Whether a message of Cockpit's own on the item waits for a place among the working sessions (SPEC
    SESSION-23). A wake-up that repeats holds its next one back meanwhile, so the session gets one."""
    return conn.execute(
        "SELECT 1 FROM messages WHERE item_id = ? AND author = 'cockpit' AND state = 'queued' AND capacity_since IS NOT NULL",
        (item_id,),
    ).fetchone() is not None


def sweeper_session(conn: sqlite3.Connection) -> str | None:
    """The session the last launch reached, if it reached one."""
    launch_record = db.kv_get(conn, "sweep_launch")
    if launch_record is None:
        return None
    launched = get_message(conn, launch_record["message_id"])
    return launched["session_id"] if launched["state"] == "sent" else None


def stop_refusal(conn: sqlite3.Connection, session: Session) -> str | None:
    """Why stopping a live session's process now would cut something off (Cockpit's idle stop, delivery.idle_stop),
    or None. An open step needs no process: the user's answer resumes the session (SPEC SESSION-15)."""
    if parts.is_standing(session.session_id):
        return parts.standing().keeps
    # A sweep session a launch moved away from (sweeper.resumable) stops like any other.
    if session.name in SWEEP_SESSION_NAMES and session.session_id == sweeper_session(conn):
        return "the sweeper closes other sessions, not itself"
    if not session.job_state:
        return "it is not a background session"
    if session.waits_on_dialog:
        return "a dialog in its terminal waits for an answer"
    if session.working_now:
        return "its turn is under way"
    if session.runs_subagent:
        return "a subagent it started still runs"
    if conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? AND state IN ('queued', 'sending')", (session.session_id,)
    ).fetchone():
        return "a message to it waits or is being sent"
    return None


def check_agent_title(fields: dict[str, Any], actor: str) -> None:
    """Refuse an agent's item write whose title is past the limit (SPEC SESSION-3). The routes check it as the
    write arrives, so an archive held while the user was on its step replays as it was accepted."""
    if not actor.startswith("agent:") or "title" not in fields:
        return
    title = fields["title"]
    words = len(title.split())
    if words > AGENT_TITLE_WORDS or len(title) > AGENT_TITLE_CHARS:
        raise Invalid(
            f"Title {title!r} has {words} words and {len(title)} characters. The limit is {AGENT_TITLE_WORDS} words and"
            f" {AGENT_TITLE_CHARS} characters. Name what the item is about in 3 to 4 words, such as"
            " \"Fix recurring reminders\"."
        )


def refuse_long_stored_title(item: sqlite3.Row | None, fields: dict[str, Any], actor: str) -> None:
    """Refuse an agent's write on an item whose stored title is still past the limit, unless the write renames it
    (SPEC SESSION-3). Add titles a to-do with the first line of the user's text; a write that left the title out
    kept it, so a whole sentence headed the item's card for as long as the task lived. A to-do of a text run on
    several models (SPEC SESSION-31) counts its title without the model's name that Add put in front of it. The
    item keeps that name in `compared_on`, so words the user adds later leave the exemption in place."""
    if item is not None:
        # The write is refused on a merged item anyway; the agent then learns where it goes instead of renaming it.
        refuse_on_merged_item(dict(item), actor)
    if not actor.startswith("agent:") or item is None or "title" in fields:
        return
    title = item["title"]
    if item["compared_on"]:
        title = title.removeprefix(f"{item['compared_on']} · ")
    words = len(title.split())
    if words <= AGENT_TITLE_WORDS and len(title) <= AGENT_TITLE_CHARS:
        return
    raise Invalid(
        f"Item {item['id']} ({item['key']}) is still titled {title!r}: {words} words and {len(title)} characters."
        f" Rename it first: put the item with \"key\": \"{item['key']}\" and a \"title\" of 3 to 4 words that names"
        f" what it is about, such as \"Fix recurring reminders\" (at most {AGENT_TITLE_WORDS} words and"
        f" {AGENT_TITLE_CHARS} characters). Then send this write again."
    )


# Words a session may use for the user in `waiting_on`, besides the user's name.
USER_WORDS = frozenset({"you", "user", "the user", "me"})


def check_agent_waiting(fields: dict[str, Any], actor: str) -> None:
    """Refuse an agent's item write that names the user as a person the item waits on (SPEC STATE-1). The user's
    part is a step: an entry with no step behind it made the item read as waiting on the user while their queue was
    empty. The routes check it as the write arrives, like `check_agent_title`."""
    if not actor.startswith("agent:") or not fields.get("waiting_on"):
        return
    name = user_name().casefold()
    names = {name, name.split()[0]} | USER_WORDS
    for entry in fields["waiting_on"]:
        # The person, without a note after it: "Sam: review of app#10" and "Sam (review)" name Sam, "Sam and Ana" does not.
        who = re.split(r"\s*[:(]|\s+[-–—]\s+", entry["who"].strip(), maxsplit=1)[0].strip().casefold()
        if entry["kind"] == "person" and who in names:
            raise Invalid(
                f"waiting_on names {entry['who']!r}, the user. Put {user_name()}'s part in a step with `cockpit step"
                f" put`, and leave {user_name()} out of waiting_on."
            )


def _check_goal(conn: sqlite3.Connection, fields: dict[str, Any]) -> None:
    goal_id = fields.get("goal_id")
    if goal_id is None:
        return
    goal = conn.execute("SELECT dropped_at FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if goal is None:
        raise Invalid(f"goal {goal_id} does not exist")
    if goal["dropped_at"]:
        raise Invalid(f"goal {goal_id} was dropped")


def upsert_item(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> dict[str, Any]:
    """Create or update the item with `fields["key"]`; only the given fields change.

    Fields the user set on the page (USER_ITEM_FIELDS) stay as the user set them when an
    agent writes; the response lists the ones it left alone in `kept`. On an item the user
    added with Add, whose summary is the user's text, an agent's summary goes to
    `agent_summary`, the owning session's latest status that the card shows beside it
    (SPEC VIEW-16). Only the user closes a task (SPEC CONTROL-17): an agent's put that would
    archive the item or move it to stage done leaves both as they are, and the user finishes it
    on the finish step the agent put first (`_ask_to_finish`), whose id the response gives in
    `finish_step`; without an open one the put is refused (`_require_finish_step`, SPEC
    CONTROL-19). `note` becomes a merged close's note or a returned finish step's check note; a
    note on any other put is refused. An agent's put
    that leaves shipped work with no next move is refused until the agent puts the finish step (`_refuse_untended`,
    SPEC STATE-5); `finish_how` says which close asked. An agent's move to stage done of an item whose PR merged closes it with
    no finish step (`_merged_pull`, SPEC CONTROL-15): the response names the PR in `merged`. So does an agent's move to stage done, with a note, of a to-do the
    user added as fire and forget (SPEC CONTROL-24) or of a recurring item (CONTROL-33): the response's `alone` is
    true. `pinned` is
    the user's alone (SPEC CONTROL-13): it sets `pinned_at`, which keeps the time of the
    first pin while the item stays pinned.
    """
    now = db.now_iso()
    note = fields.get("note", "")
    merge = _merged_pull(conn, fields, actor)
    merged = None
    with db.transaction(conn):
        _check_goal(conn, fields)  # here: asking GitHub above takes seconds, and the user can drop the goal meanwhile
        existing = db.row(conn.execute("SELECT * FROM items WHERE key = ?", (fields["key"],)).fetchone())
        if existing is not None:
            refuse_on_merged_item(existing, actor)
            if existing["merged_into"] is not None and "archived" in fields and not fields["archived"]:
                main = joined_item(conn, existing["id"])
                raise Conflict(f"Item {existing['id']} ({existing['title']}) was merged into item {main}. Open item {main} instead.")
        # Only a put that leaves shipped work with no next move is refused (SPEC STATE-5): one that finds it so goes
        # through, so a finish step the user dismissed is not asked for again on every put.
        untended = existing is not None and _shipped_untended(conn, existing, None)
        unwoken_before = existing is not None and _unwoken(existing) is not None
        changes = {name: value for name, value in fields.items() if name not in ("key", "note", "pinned")}
        if (changes.get("project") or "").strip().casefold() in COCKPIT_PROJECT_SPELLINGS:
            changes["project"] = COCKPIT_PROJECT
        elif (changes.get("project") or "").strip():
            # Every task is in a project that exists (SPEC CONTROL-26): a session decides between the projects
            # and a new one it creates, rather than a new spelling starting one by accident.
            found = projects.resolve(conn, changes["project"])
            if found is None:
                raise projects.unknown(conn, changes["project"])
            changes["project"] = found
        elif "project" in changes:
            changes["project"] = ""
        if "pinned" in fields:
            if actor != "user":
                raise Forbidden(f"only {user_name()} pins or unpins an item")
            changes["pinned_at"] = ((existing and existing["pinned_at"]) or now) if fields["pinned"] else None
        # Hide picture and Show picture on the card's ⋯ are the user's alone (SPEC NEXT-68).
        if "cover_hidden" in fields and actor != "user":
            raise Forbidden(f"only {user_name()} hides or shows an item's picture")
        kept: list[str] = []
        closing = bool(changes.get("archived")) or changes.get("stage") == "done"
        finishes = None
        alone = False
        # Which exception an agent's close with no finish step used, kept on its event.
        alone_recurring = False
        if actor != "user":
            # What the agent's close would have done: the user decides it on the finish step. A task the user
            # already finished (stage done) or closed asks nothing more, and keeps its stage: a close that also
            # names a stage does not bring it back.
            if existing and (existing["archived"] or existing["stage"] == "done"):
                if closing:
                    changes.pop("stage", None)
            elif changes.get("archived"):
                finishes = "close"
            elif changes.get("stage") == "done":
                finishes = "complete"
            # The PRs GitHub was asked about must still be the item's: a put in between may have changed its links.
            if (
                finishes == "complete" and merge is not None and existing is not None
                and _pulls_of(existing, fields) == merge[1] and _merge_closes(conn, existing)
            ):
                finishes = None
                merged = merge[0]
            else:
                # A fire-and-forget to-do's session closes it itself (SPEC CONTROL-24), and so does the session of
                # a schedule's latest run's own item when the run has nothing to report (CONTROL-33), on the terms a
                # merge does. A recurring item that several runs share stays open for the next run.
                if (
                    finishes == "complete" and existing is not None
                    and (existing["fire_and_forget"] or _schedule_run(conn, existing)) and _merge_closes(conn, existing)
                ):
                    if not note.strip():
                        what = "to-do is fire and forget" if existing["fire_and_forget"] else "item is a recurring run"
                        raise Invalid(FORGOTTEN_NOTE.format(what=what, user=user_name()))
                    finishes = None
                    alone = True
                    alone_recurring = not existing["fire_and_forget"]
            if finishes is not None:
                _require_finish_step(conn, existing)
            if changes.get("archived"):
                del changes["archived"]
            if changes.get("stage") == "done" and merged is None and not alone:
                del changes["stage"]
            if existing is not None and existing["stage"] == "done" and "stage" in changes:
                # Moving a finished task to another stage reopens it (SPEC CONTROL-27); a close put, whose stage
                # Cockpit drops above, and a put of its summary or links do not.
                refuse_on_closed_item(existing, actor, f"This put would move it back to stage {changes['stage']}.")
        if note and not closing:
            raise Invalid("a note goes only with a put that archives the item or moves it to stage done")
        if existing is not None and actor != "user":
            # The user's words on an item they added stay; the session's own line on it is its status beside them.
            if "summary" in changes and "summary" in existing["user_fields"]:
                changes["agent_summary"] = changes.pop("summary")
            kept = sorted(
                name for name in changes if name in existing["user_fields"] and changes[name] != existing[name]
            )
            changes = {name: value for name, value in changes.items() if name not in existing["user_fields"]}
        if actor == "user":
            chosen = set(existing["user_fields"] if existing else []) | (changes.keys() & USER_ITEM_FIELDS)
            edited = sorted(changes.keys())
            changes["user_fields"] = sorted(chosen)
        values = _encode(changes, ITEM_JSON) | {"updated_at": now, "updated_by": actor}
        if changes.get("stage") == "done" and not (existing and existing["stage"] == "done"):
            values["done_at"] = now
        if changes.get("archived") and not (existing and existing["archived"]):
            values |= {"archived_at": now, "archived_by": actor}
        if existing is None:
            if fields["key"].startswith("todo-"):
                raise NotFound(f"no item with key {fields['key']}; only {user_name()}'s Add makes a todo- item")
            if not fields.get("title"):
                raise Invalid("a new item needs a title")
            values |= {"key": fields["key"], "created_at": now}
            columns = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            item_id = conn.execute(f"INSERT INTO items ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid
        else:
            item_id = existing["id"]
            assignments = ", ".join(f"{name} = ?" for name in values)
            conn.execute(f"UPDATE items SET {assignments} WHERE id = ?", (*values.values(), item_id))
        assert item_id is not None
        stage_before = existing["stage"] if existing else None
        stage_after = changes.get("stage", stage_before)
        if existing is None:
            patterns.record(conn, "item.stage", actor, item_id, None, None, {"from": None, "to": stage_after})
        else:
            record_stage(conn, actor, existing["id"], stage_before, stage_after)
        if actor == "user":
            # Lowering the priority sets the item aside, which the sweeper reads (SPEC RANK-14).
            before = existing["priority"] if existing else None
            lowered = before is not None and PRIORITY_ORDER.index(changes.get("priority", before)) < PRIORITY_ORDER.index(before)
            # An edit of `archived` keeps its value: the close count reads the user's latest one (closed_by_user).
            archived = {"archived": bool(changes["archived"])} if "archived" in changes else {}
            patterns.record(conn, "item.edited", actor, item_id, None, None, {"fields": edited, "aside": lowered} | archived)
        if merged is not None:
            _close_by_agent(conn, item_id, "item.merged", {"pull": merged, "note": note}, actor, note, now)
        elif alone:
            # The event keeps which exception the close used, so a later edit of the item's flags does not relabel it.
            data = {"note": note, "recurring": alone_recurring}
            _close_by_agent(conn, item_id, "item.finished_alone", data, actor, note, now)
        item = get_item(conn, item_id)
        if finishes is None and actor.startswith("agent:") and not untended and _shipped_untended(conn, item, None):
            what = f"This put leaves new item {item['key']}" if existing is None else f"This put leaves item {item_id}"
            _refuse_untended(conn, item, what, existing is None, None, None)
        unwoken = _unwoken(item) if actor.startswith("agent:") and finishes is None else None
        if unwoken is not None and ("waiting_on" in fields or not unwoken_before):
            raise Invalid(UNWOKEN.format(what=unwoken))
        finish_step = _ask_to_finish(conn, item, actor, note, now) if finishes else None
        # The user's close in All work ends the timer on the item's step, as Close item does (SPEC CONTROL-17).
        archived_now = item["archived"] and not (existing and existing["archived"])
        on = running_step(conn) if archived_now and actor == "user" else None
        stopped = on is not None and get_step(conn, on)["item_id"] == item_id and _stop_timer(conn, on, "dismiss", now) > 0
        if archived_now:
            _drop_away(conn, item_id)
        # Archiving or restoring an item changes which steps count for the queue.
        if archived_now and actor == "user":
            # Archiving leaves the steps' fields as they were, so they say which ones showed in the queue.
            steps = db.rows(conn.execute("SELECT * FROM steps WHERE item_id = ? AND status = 'open'", (item_id,)).fetchall())
            moment = datetime.now(UTC)
            _resort_after_close(conn, moment, any(_in_queue(other, moment) for other in steps))
        else:
            moment = datetime.now(UTC)
            if existing and existing["archived"] and not item["archived"]:
                restored = [row[0] for row in conn.execute(
                    "SELECT id FROM steps WHERE item_id = ? AND status = 'open'", (item_id,)
                )]
                archived_at = conn.execute(
                    "SELECT MAX(at) FROM events WHERE item_id = ? AND kind = 'item.edited'"
                    " AND json_extract(data, '$.archived') = 1", (item_id,)
                ).fetchone()[0]
                left = rank.parse_time(archived_at or existing["updated_at"])
                assert left is not None
                _give_back_places(conn, restored, left, moment)
            fill_queue(conn, moment)
        if finish_step:  # a new or returned finish step takes a place by its score, as a step put does
            _swap_places(conn, datetime.now(UTC))
    if stopped:
        release_held(conn)
    return get_item(conn, item_id) | {
        "kept": kept, "held": None, "finish_step": finish_step, "finish_how": finishes if finish_step else None,
        "merged": merged, "alone": alone,
    }


# Why an agent's close of an item with no open finish step is refused (SPEC CONTROL-19).
NO_FINISH_STEP = (
    "{first} a step with need {need}, with what {user} asked and when, what was done and how it was"
    " checked, what is left and who has it, and a closing answer. That step asks {user} to close the task, and the"
    " item keeps the stage its work is in. A close put closes an item with no finish step only while no other step"
    " is open on it, and only for a merged PR once GitHub confirms the merge, a to-do {user} added as fire and forget,"
    " or a scheduled run's own recurring item when the run has nothing to report; the last two need a note. An item"
    " that several runs share stays open, so the next run can put its step."
)


# The start of the key of the item `schedules.start_run` makes for each run; only the scheduler makes one.
SCHEDULE_RUN_KEY = "note:schedule-"


def _schedule_run(conn: sqlite3.Connection, item: dict[str, Any]) -> bool:
    """Whether the item is the one `schedules.start_run` made for a schedule's latest run.

    The scheduler alone writes `last_item_id`, so an item an agent made, or a run's item once the next run has
    started, does not count.
    """
    return bool(item["recurring"]) and conn.execute(
        "SELECT 1 FROM schedules WHERE last_item_id = ?", (item["id"],),
    ).fetchone() is not None


# The events of an agent's close that asks no finish step (`_close_by_agent`), as an SQL list.
AGENT_CLOSES = "('item.merged', 'item.finished_alone')"

# Why an agent's close of a fire-and-forget to-do (SPEC CONTROL-24) or a recurring item (CONTROL-33) without a note
# is refused.
FORGOTTEN_NOTE = (
    "This {what}: a put with stage done closes it with no finish step, and {user} reads only its"
    ' note, in one line on their next step. Add a "note" saying what was done and where it is.'
)


def _require_finish_step(conn: sqlite3.Connection, item: dict[str, Any] | None) -> None:
    """An agent's close needs a finish step open on the item: the session that closes a task writes it, checked
    like any step, rather than Cockpit filling a form around its note (SPEC CONTROL-19). The refusal names the need
    to put: a withdrawn finish step's, to write it again, or else the first one free. While another card is open on
    the item, the finish step is refused beside it (`refuse_second_card`), so the refusal names that card first."""
    steps = [] if item is None else db.rows(
        conn.execute("SELECT need, status, withdrawn_at FROM steps WHERE item_id = ? ORDER BY id", (item["id"],)).fetchall()
    )
    finishing = [step for step in steps if rank.finishing(step)]
    if any(step["status"] == "open" and not step["withdrawn_at"] for step in finishing):
        return
    need = _finish_need(finishing)
    card = None if item is None else next(iter(_cards(conn, item["id"], need)), None)
    if item is None:
        first = ("This item does not exist yet, so it has no finish step. Put the item first at the stage its work is"
                 " in, then")
    elif card is not None:
        first = (
            f"No finish step is open on this item. Step {card['id']} (need {card['need']}) is its open card, and a"
            f" task shows one card at a time, so a finish step is refused beside it. Close step {card['id']} once"
            f" its ask is settled, or withdraw it with `cockpit step withdraw {card['id']}` and keep what it asks in"
            " the finish step's what is left. Then put"
        )
    else:
        first = "No finish step is open on this item. Put it first:"
    raise Invalid(NO_FINISH_STEP.format(first=first, need=need, user=user_name()))


def _check_closes(conn: sqlite3.Connection, item_id: int, closes: list[dict[str, Any]], actor: str) -> None:
    """A step's list of tasks to close (SPEC CONTROL-23) names open tasks, each once and with why it is done. The
    step's own item is not on it: its finish step closes it."""
    listed: set[int] = set()
    for entry in closes:
        other = entry["item_id"]
        if other == item_id:
            raise Invalid(f"the list names the step's own item {item_id}; its finish step closes it")
        if other in listed:
            raise Invalid(f"the list names item {other} twice")
        listed.add(other)
        if not entry["why"].strip():
            raise Invalid(f"item {other} needs a why: what shows the task is done")
        try:
            _check_step_text({"body": entry["why"]}, "complete", actor)
        except Invalid as error:
            raise Invalid(f"the why for item {other} becomes its finish step's body: {error}") from None
        item = get_item(conn, other)
        if item["archived"] or item["stage"] == "done":
            raise Invalid(f"item {other} is already {'closed' if item['archived'] else 'complete'}")


def _check_core_links(links: list[dict[str, str]]) -> None:
    """A step's core links are at most CORE_LINKS_MAX, each to a different address; the request body checks each
    label and address."""
    if len(links) > CORE_LINKS_MAX:
        raise Invalid(
            f"core_links has {len(links)} links; the limit is {CORE_LINKS_MAX}. Name the links the step is about;"
            " the task's other links show under Other beside them"
        )
    seen: set[str] = set()
    for link in links:
        if link["url"] in seen:
            raise Invalid(f"core_links names {link['url']} twice")
        seen.add(link["url"])


def finish_step_for(conn: sqlite3.Connection, item_id: int, why: str, actor: str) -> int:
    """The step a task on a list to close (SPEC CONTROL-23) finishes from: its open finish step, or else a new one
    that `actor`, the session that listed it, writes from its why. The finish and its Undo then keep a step as Task
    done's do. A task closed or completed since the list, also by a merge (CONTROL-15), is refused."""
    item = get_item(conn, item_id)
    if item["archived"] or item["stage"] == "done":
        raise Conflict(f"item {item_id} is already {'closed' if item['archived'] else 'complete'}")
    steps = db.rows(conn.execute("SELECT id, need, status, withdrawn_at FROM steps WHERE item_id = ? ORDER BY id", (item_id,)).fetchall())
    finishing = [step for step in steps if rank.finishing(step)]
    ready = next((step["id"] for step in finishing if step["status"] == "open" and not step["withdrawn_at"]), None)
    if ready is not None:
        return ready
    need = _finish_need(finishing)
    fields = {"item_id": item_id, "need": need, "ask": "Is this task done?", "body": why}
    return upsert_step(conn, fields, actor)["step"]["id"]


def _finish_need(finishing: list[dict[str, Any]]) -> str:
    """The need an agent puts an item's finish step on, given its finish steps: a withdrawn one's, to write it
    again, or else the first one free."""
    withdrawn = next((step["need"] for step in finishing if step["status"] == "open"), None)
    return withdrawn or _free_finish_need({step["need"] for step in finishing})


def _free_finish_need(taken: set[str]) -> str:
    """The first finish need an item has free: complete, then complete:2 and on (a closed need stays closed)."""
    return next(need for need in ("complete", *(f"complete:{n}" for n in range(2, len(taken) + 2))) if need not in taken)


def _merged_pull(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> tuple[str, list[str]] | None:
    """The item's first own PR, as `owner/repo#number`, and every PR the item names, when an agent's put moves the
    open item to stage done and GitHub reports each own PR merged: a merge needs no finish step from the user (SPEC
    CONTROL-15). The item's own PRs are its `gh:` key's and the linked ones the user opened; a linked PR someone
    else opened is there for reference."""
    if actor == "user" or fields.get("stage") != "done" or fields.get("archived"):
        return None
    existing = db.row(conn.execute("SELECT * FROM items WHERE key = ?", (fields["key"],)).fetchone())
    if existing is None or existing["archived"] or existing["stage"] == "done":
        return None
    refs = _pulls_of(existing, fields)
    if not refs:
        return None
    keyed = github.GH_KEY.match(existing["key"])
    key = f"{keyed[1]}#{keyed[2]}" if keyed else None
    try:
        merges = github.ask_merges(refs)
    except github.GitHubError as exc:
        log.error("could not ask GitHub whether %s merged, so item %s gets a finish step: %s", ", ".join(refs), existing["id"], exc)
        return None
    own = [ref for ref in refs if merges[ref].mine or (ref == key and merges[ref].pull)]
    return (own[0], refs) if own and all(merges[ref].merged for ref in own) else None


def _pulls_of(item: dict[str, Any], fields: dict[str, Any]) -> list[str]:
    """The PRs the item names as the put leaves it: the put's links replace the item's."""
    return stages.pull_refs(item | ({"links": fields["links"]} if "links" in fields else {}))


def _merge_closes(conn: sqlite3.Connection, item: dict[str, Any]) -> bool:
    """Whether the merge of the item's PR closes it now: no step but a finish step is open on it, the user handed
    none of those back to an agent (what they asked may go beyond the merge, SPEC CONTROL-15), and the user is not
    on one of its steps. Otherwise the user finishes it on a finish step, which shows what is still open."""
    open_steps = db.rows(
        conn.execute("SELECT * FROM steps WHERE item_id = ? AND status = 'open' AND withdrawn_at IS NULL", (item["id"],)).fetchall()
    )
    on = running_step(conn)
    return all(
        rank.finishing(step) and step["handoff_message_id"] is None and step["id"] != on
        for step in open_steps
    )


def _close_by_agent(
    conn: sqlite3.Connection, item_id: int, kind: str, data: dict[str, Any], actor: str, note: str, now: str
) -> None:
    """Record an agent's close that asks no finish step: an `item.merged` event for an item whose PR merged (SPEC
    CONTROL-15), an `item.finished_alone` event for a fire-and-forget to-do (CONTROL-24) or a recurring item
    (CONTROL-33). Also a closure, which the
    item's row in Finished this week names (`how_done`). Its
    finish steps close as done."""
    _record_closure(conn, "item", item_id, item_id, "stage done", actor, now, note)
    patterns.record(conn, kind, actor, item_id, None, None, data)
    _drop_away(conn, item_id)
    finishing = [
        step for step in db.rows(conn.execute("SELECT * FROM steps WHERE item_id = ? AND status = 'open'", (item_id,)).fetchall())
        if rank.finishing(step)
    ]
    for step in finishing:
        conn.execute(
            "UPDATE steps SET status = 'done', closed_at = ?, handoff_message_id = NULL, withdrawn_at = NULL,"
            " queued_at = NULL, updated_at = ?, updated_by = ? WHERE id = ?",
            (now, now, actor, step["id"]),
        )
        _record_closure(conn, "step", step["id"], item_id, "done", actor, now, note)
        patterns.record_step(conn, "done", actor, get_step(conn, step["id"]))


def _shipped_untended(conn: sqlite3.Connection, item: dict[str, Any], closing: int | None) -> bool:
    """Shipped work with no next move (SPEC STATE-5): the item is on prod, open, with nothing in `waiting_on` and no
    open step but step `closing`, which an agent is closing. A step whose close or withdraw is held until the user's
    timer stops counts as closed, so the close of another step that would leave none is refused now, not that held
    close when it replays. An agent's put or close that leaves it so is refused
    (`_refuse_untended`), so it does not sit under "no one has the next move" until a sweep."""
    if item["stage"] != "prod" or item["archived"] or item["waiting_on"]:
        return False
    return conn.execute(
        f"SELECT 1 FROM steps s WHERE s.item_id = ? AND s.id IS NOT ? AND {OPEN} AND NOT {HELD_CLOSE}",
        (item["id"], closing),
    ).fetchone() is None


def _unwoken(item: dict[str, Any]) -> str | None:
    """Why the open item would wait with nothing to wake it (SPEC STATE-8), or None. Each wait on a bot, a person or a
    release says when to look again (`until`); Cockpit wakes the item's session then, or sooner when the wait's
    check holds (wakes.py). An agent's own session is its work's waker, and stall detection notices when it stops
    (SPEC SWEEP-20)."""
    if item["archived"] or item["stage"] == "done":
        return None
    bare = [entry for entry in item["waiting_on"] if entry["kind"] != "agent" and not entry.get("until")]
    return f"waiting_on has {bare[0]['kind']} {bare[0]['who']!r} with no until" if bare else None


# Why an agent's put that leaves an item waiting with nothing to wake it is refused (SPEC STATE-8).
UNWOKEN = (
    "Nothing would wake this item again: {what}. Give each bot, person or release in waiting_on an until, the time"
    " Cockpit wakes the item's session to look again, and, where Cockpit can check it, a check that wakes it sooner,"
    ' such as {{"kind": "reached", "stage": "prod", "pulls": ["<PR url>"]}} for a release.'
)


# Why an agent's put or close that leaves shipped work with no next move is refused (SPEC STATE-5).
UNTENDED = (
    "{what} on prod with nothing in waiting_on and no open step, so no one would have its next move. {first} its"
    " finish step on need {need}{session}, with an ask that names the change in plain words, where {user} sees it,"
    " how you checked it, and a closing answer. {then} When work is left, put a step or waiting_on that holds it instead."
)
# The why of a returned finish step whose reply is one sentence.
REPLIED_WHY = "{who} replied to your message here. Your press closes the task."
# Where the first sentence of an agent's note ends: at a full stop, question or exclamation mark before a space, or
# at a line break.
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\s*\n\s*")


def _refuse_untended(
    conn: sqlite3.Connection, item: dict[str, Any], what: str, new: bool, closing: int | None, holder: str | None
) -> None:
    """An agent's put or close that would leave shipped work with no next move is refused until the agent puts the
    item's finish step (SPEC STATE-5): the session that shipped the work knows what changed, and Cockpit only has its
    status to quote. Raised inside the caller's transaction, so nothing of the put or close is kept. `closing` is the
    step being closed. While it is open it is the item's card, so the finish step is refused beside it
    (`refuse_second_card`): the agent withdraws it first, which shipped work allows, and closes it after. `holder` is
    the session a step being closed is handed to: its finish step closes that step too (`last_handed_step`), so
    nothing is left to do again."""
    finishing = [
        step for step in db.rows(conn.execute("SELECT need, status FROM steps WHERE item_id = ? ORDER BY id", (item["id"],)).fetchall())
        if rank.finishing(step)
    ]
    first, then = "First put", "Then do this again."
    if new:
        first = "Put the item first at the stage before prod, then put"
    elif holder:
        then = "That one put closes this handed step too."
    elif closing is not None:
        first = (
            f"A task shows one card at a time, so first withdraw step {closing} with `cockpit step withdraw {closing}`,"
            " then put"
        )
        then = f"Then close step {closing} again."
    raise Invalid(UNTENDED.format(
        what=what, first=first, need=_finish_need(finishing), user=user_name(),
        session=f" with session_id {holder}" if holder else "", then=then,
    ))


def _clip(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _task_lines(item: dict[str, Any]) -> list[str]:
    """Where the task stands, the line a finish step Cockpit writes opens with, so the user recalls the task without
    opening its history. The task's title heads every step already."""
    stands = _stands(item)
    return [f"**Where it stands:** {_clip(stands, 300)}"] if stands else []


def _stands(item: dict[str, Any]) -> str:
    """Where the task stands in the session's words, or "" when that only repeats the title."""
    # On a to-do the user added, the summary is the user's own words and the session's status is kept apart.
    stands = ((item["agent_summary"] if _asked_by_user(item) else item["summary"]) or "").strip()
    return "" if stands == item["title"] else stands


def _returned_finish_text(item: dict[str, Any], who: str, note: str, asked: dict[str, Any]) -> dict[str, str]:
    """The ask, why and body of a finish step the user handed an agent, which the agent gives back with its reply
    (`note`): the user's message and the reply first, then where the task stands, so the user finds the
    answer on the step they asked on (SPEC NEXT-37). The ask is the reply's
    first sentence, what was done ("PR renamed"), and the why the rest of it. The answers and reply hint belonged
    to the ask this replaces, such as "Deploy now" on a step that asked whether to deploy, so they go, and Task
    done is the step's key."""
    sentences = SENTENCE_END.split(note.strip(), maxsplit=1)
    rest = sentences[1] if len(sentences) > 1 else ""
    ask = _clip(sentences[0].removesuffix("."), TEXT_LIMITS["ask"])
    why = _clip(f"{who}: {rest}", TEXT_LIMITS["why"]) if rest else REPLIED_WHY.format(who=who)
    # The reply shows whole in the body only when the ask and why had to cut it; otherwise the step would say it
    # twice.
    whole = ask == sentences[0].removesuffix(".") and (not rest or why == f"{who}: {rest}")
    lines = _reply_lines(asked, who, note)
    body = "\n\n".join([*(lines[:-1] if whole else lines), *_task_lines(item)])
    return {"ask": ask, "why": why, "body": body, "answers": "[]", "reply_hint": ""}


def _reply_lines(asked: dict[str, Any], who: str, note: str) -> list[str]:
    """The first lines of a step an agent gives back: the user's message on it, then the agent's reply. A hand-off
    by Run or Allow is Cockpit's message, which the user did not write, so only the reply shows."""
    reply = f"**{who}'s reply:** {_clip(note, 800)}"
    if asked["author"] != "user":
        return [reply]
    moment = rank.parse_time(asked["created_at"])
    when = f" on {moment.day} {moment:%b}" if moment else ""
    return [f"**You wrote{when}:** {_clip(asked['text'], 300)}", reply]


def _version_snapshot(row: sqlite3.Row) -> tuple[Any, ...]:
    """Compare step_versions rows semantically, normalizing JSON fields so compact and spaced JSON match."""
    values: list[Any] = []
    for field in history.VERSION_FIELDS:
        raw = row[field]
        if field in history.VERSION_JSON and isinstance(raw, str):
            try:
                values.append(history.card_text(field, json.loads(raw)))
                continue
            except ValueError:
                pass
        values.append(raw)
    return tuple(values)


def _rewritten_since_handoff(
    conn: sqlite3.Connection, step_id: int, asked: dict[str, Any], *, finishing: bool
) -> bool:
    """Whether an agent changed the step's text after the user handed it over (`asked`).

    On a finish step, uses `return_baseline` (captured after pre-hand-off held edits applied, separate from
    `step_version` which NEXT-17 uses for the card the user saw). Legacy pre-migration hand-offs have
    `return_baseline = NULL` and compare strictly later timestamps so an unchanged same-second card is not mistaken
    for a rewrite. Ordinary steps keep using `step_version`. Comparing normalized snapshots ensures reverting to the
    exact pre-hand-off card does not keep stale buttons."""
    baseline_id = asked.get("return_baseline") if finishing else asked["step_version"]
    if baseline_id is None:
        if finishing:
            return bool(conn.execute(
                "SELECT 1 FROM step_versions WHERE step_id = ? AND actor != 'user'"
                " AND julianday(at) > julianday(?)",
                (step_id, asked["created_at"]),
            ).fetchone())
        return bool(conn.execute(
            "SELECT 1 FROM step_versions WHERE step_id = ? AND actor != 'user' AND id > 0",
            (step_id,),
        ).fetchone())
    cols = ", ".join(history.VERSION_FIELDS)
    latest = conn.execute(
        f"SELECT {cols} FROM step_versions WHERE step_id = ? AND actor != 'user' AND id > ?"
        " ORDER BY id DESC LIMIT 1",
        (step_id, baseline_id),
    ).fetchone()
    if latest is None:
        return False
    baseline = conn.execute(
        f"SELECT {cols} FROM step_versions WHERE id = ?",
        (baseline_id,),
    ).fetchone()
    return baseline is None or _version_snapshot(latest) != _version_snapshot(baseline)


def _legacy_stale_controls(conn: sqlite3.Connection, step: dict[str, Any], asked: dict[str, Any]) -> dict[str, str]:
    """On a pre-migration handed finish step whose ask was rewritten before upgrade, drop answers or reply_hint
    carried over unchanged from the pre-hand-off card (SPEC NEXT-37)."""
    if asked.get("return_baseline") is not None or not asked.get("step_ask") or step["ask"] == asked["step_ask"]:
        return {}
    before = conn.execute(
        "SELECT answers, reply_hint FROM step_versions WHERE step_id = ? AND julianday(at) <= julianday(?)"
        " ORDER BY id DESC LIMIT 1",
        (step["id"], asked["created_at"]),
    ).fetchone()
    if before is None:
        return {}
    cleared: dict[str, str] = {}
    try:
        old_answers = json.loads(before["answers"]) if isinstance(before["answers"], str) else before["answers"]
    except ValueError:
        old_answers = before["answers"]
    if step["answers"] and step["answers"] == old_answers:
        cleared["answers"] = "[]"
    if step["reply_hint"] and step["reply_hint"] == before["reply_hint"]:
        cleared["reply_hint"] = ""
    return cleared


def _answer_on_step(conn: sqlite3.Connection, step: dict[str, Any], actor: str, note: str, now: str) -> None:
    """An agent gives back a step the user handed it: its reply to the user's message goes first on that step
    (SPEC NEXT-37), inside the caller's transaction. A finish step that an agent rewrote since the hand-off keeps
    that card and opens its body with the user's message and the reply; one left as it was is written again from
    the item and the reply (`_returned_finish_text`), whose note `_require_done_note` asks for, dropping the old
    buttons and reply hint. Another step that an agent wrote again since the hand-off keeps that text; one left as
    it was opens with the message and the note, and without a note it stays with the agent, since its text answers
    nothing yet."""
    asked = get_message(conn, step["handoff_message_id"])
    who = actor.removeprefix("agent:")
    finishing = rank.finishing(step)
    rewritten = _rewritten_since_handoff(conn, step["id"], asked, finishing=finishing)
    if finishing:
        if rewritten:
            text = {"body": "\n\n".join([*_reply_lines(asked, who, note), step["body"]]).rstrip()}
            text |= _legacy_stale_controls(conn, step, asked)
        else:
            text = _returned_finish_text(get_item(conn, step["item_id"]), who, note, asked)
    elif rewritten:
        return
    elif not note.strip():
        words = asked["text"] if len(asked["text"]) <= 200 else asked["text"][:199] + "…"
        raise Invalid(
            f"{user_name()} handed you step {step['id']} with this message: \"{words}\". The step still reads as"
            " before. Put the answer on it first with `cockpit step put` on the same item and need: its first lines"
            f" answer each question plainly, and its ask is what {user_name()} decides now. Then return it. Or return"
            f" it with --note \"<your reply>\"; Cockpit puts your reply first on the step, under {user_name()}'s"
            " message."
        )
    else:
        text = {"body": "\n\n".join([*_reply_lines(asked, who, note), step["body"]]).rstrip()}
    assignments = ", ".join(f"{name} = ?" for name in text)
    conn.execute(f"UPDATE steps SET {assignments} WHERE id = ?", (*text.values(), step["id"]))
    history.record_version(conn, step["id"], actor, now)


def _require_done_note(conn: sqlite3.Connection, step: dict[str, Any], note: str) -> None:
    """An agent gives back a finish step the user handed it with a message only with a note on what came of that
    message, which the user reads on the step as its check note (SPEC CONTROL-15)."""
    if not note.strip():
        raise Invalid(_keep_handed_finish(conn, step))


def _keep_handed_finish(conn: sqlite3.Connection, step: dict[str, Any]) -> str:
    """Why an agent keeps a finish step the user handed it until all the user's message asked is done."""
    asked = get_message(conn, step["handoff_message_id"])["text"]
    words = asked if len(asked) <= 200 else asked[:199] + "…"
    return (
        f"Step {step['id']} asks {user_name()} to finish item {step['item_id']}. {user_name()} handed it to you with"
        f" this message: \"{words}\". Give it back once all of that is done, with a note that says what was done,"
        " such as --note \"The Tasks CSV export now includes completed tasks. The export check passed.\""
        " While part of it is pending,"
        " such as a PR to merge and ship or a review, keep the step and set the item's waiting_on (if you rewrite"
        " the step's ask while waiting, rewrite it again to the finished card before returning it)."
    )


def _ask_to_finish(conn: sqlite3.Connection, item: dict[str, Any], actor: str, note: str, now: str) -> int:
    """An agent would have closed the item: the user finishes it on the item's open finish step instead (SPEC
    CONTROL-17), which `upsert_item` makes sure is there (SPEC CONTROL-19). It stays as it is, unless the user handed
    it to an agent ("not done yet"): then it comes back to the user, with the note as its check note, which an
    agent's close must give (`_require_done_note`). Returns the step's id."""
    shown = next(
        step for step in db.rows(conn.execute(
            "SELECT * FROM steps WHERE item_id = ? AND status = 'open' AND withdrawn_at IS NULL ORDER BY id", (item["id"],)
        ).fetchall())
        if rank.finishing(step)
    )
    if shown["handoff_message_id"] is not None:
        _require_done_note(conn, shown, note)
        _answer_on_step(conn, shown, actor, note, now)
        conn.execute(
            "UPDATE steps SET handoff_message_id = NULL, checked_at = ?, checked_by = ?, check_note = ?,"
            " updated_at = ?, updated_by = ? WHERE id = ?",
            (now, actor, note, now, actor, shown["id"]),
        )
        patterns.record_step(conn, "return", actor, get_step(conn, shown["id"]))
    return shown["id"]


def item_by_ref(conn: sqlite3.Connection, ref: str) -> dict[str, Any]:
    """The item, by its number or its key, with every step it ever had (open, closed, withdrawn), so an agent sees
    which needs are taken, and the user's messages on it, so a session that closes a task it did not work on can say
    what the user asked (SPEC CONTROL-19). Cockpit's messages name items by number, so agents look them up by it."""
    item = _item_by_ref(conn, ref)
    steps = db.rows(conn.execute("SELECT * FROM steps WHERE item_id = ? ORDER BY id", (item["id"],)).fetchall())
    messages = db.rows(conn.execute(
        "SELECT id, step_id, step_ask, text, created_at FROM messages WHERE item_id = ? AND author = 'user' ORDER BY id",
        (item["id"],),
    ).fetchall())
    return _with_attachments(conn, [item])[0] | {"steps": steps, "messages": messages}


def patch_item(conn: sqlite3.Connection, item_id: int, fields: dict[str, Any], actor: str) -> dict[str, Any]:
    key = get_item(conn, item_id)["key"]
    return upsert_item(conn, fields | {"key": key}, actor)


def untriaged_ids(conn: sqlite3.Connection) -> set[int]:
    """The items the user added that wait for the sweeper (UNTRIAGED)."""
    return {record["id"] for record in conn.execute(f"SELECT i.id FROM items i WHERE {UNTRIAGED}").fetchall()}


def unlinked_warnings(conn: sqlite3.Connection) -> list[str]:
    """A warning for each item, not archived and still without a session, for which Cockpit
    started a session whose UUID it did not find (UNLINKED_NEW)."""
    records = conn.execute(
        "SELECT m.id, m.item_id, m.detail, i.title FROM messages m JOIN items i ON i.id = m.item_id"
        f" WHERE {UNLINKED_NEW} AND i.archived = 0 AND json_array_length(i.sessions) = 0 ORDER BY m.id"
    ).fetchall()
    return [
        f"Item {record['item_id']} ({record['title']}) has no session. Message {record['id']}: {record['detail'].rstrip('.')}."
        " Find the session's UUID with `claude agents` and put it in the item's sessions, or archive the item."
        for record in records
    ]


def newer_database_warnings(conn: sqlite3.Connection) -> list[str]:
    """A warning when a newer Cockpit has changed the database past the versions this code knows (db.migrate)."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version <= len(db.MIGRATIONS):
        return []
    return [
        f"Database version {version} is newer than this Cockpit supports ({len(db.MIGRATIONS)})."
        " If the page has problems, use the newer Cockpit."
    ]


def clip_title(text: str) -> str:
    """The title Add gives a to-do: the text's first line, clipped to TITLE_CHARS."""
    first_line = text.split("\n", 1)[0].strip()
    return first_line if len(first_line) <= TITLE_CHARS else first_line[: TITLE_CHARS - 1] + "…"


def add_item(
    conn: sqlite3.Connection, text: str, part: dict[str, str] | None, pinned: bool, start: dict[str, str | None],
    fire_and_forget: bool, priority: str | None, compared_on: str | None,
) -> dict[str, Any]:
    """The user adds an item with Add: a to-do the sweeper picks up (SPEC CONTROL-8, SESSION-5).

    The user's text is the summary, which stays as the user wrote it (it is in
    `user_fields`); its first line, clipped, is the title, which the sweeper may
    rename. A part of the page the user attached ({target, quote}, SPEC CONTROL-9)
    ends the summary on a line of its own. A text past ADD_SUMMARY_CHARS goes
    whole on the item as a page, and the summary keeps its start with a line
    that names the page. A `pinned` to-do starts in the Pinned
    list (SPEC CONTROL-13). `priority` is the level the user picked in the Add
    form (SPEC CONTROL-10), or None when they picked none; then "Urgent", "high
    priority" or "low priority" in the text sets it. Either way it is the user's
    own value, as their edit would be (SPEC RANK-17).
    `start` holds the provider, model, effort and account the user picked for
    its session (SPEC SESSION-22), each None for the default; the session
    started for it gets them (create_message). A `fire_and_forget` to-do's
    session works to the end on its own and closes it itself (SPEC CONTROL-24).
    `compared_on` is the label of this to-do's model when the user runs the same
    text on several models (`add_on_models`, SPEC SESSION-31), else None: the
    item keeps it, its title starts with it and its text ends with COMPARE_NOTE.
    The key is `todo-<id>`, a form agents' keys cannot take. Returns the item as
    `state.items` shows it.
    """
    text = text.strip()
    if not text:
        raise Invalid("the item's text is empty")
    if len(text) > ADD_MAX_CHARS:
        raise Invalid(f"the item's text is over {ADD_MAX_CHARS:,} characters")
    clauses = [" ".join(clause.split()) for clause in ADD_CLAUSE_BREAK.split(text)]
    if priority is None:
        priority = next(
            (name for name, words in ADD_PRIORITY_WORDS if any(words.fullmatch(clause) for clause in clauses)), None
        )
    title = clip_title(f"{compared_on} · {text}" if compared_on else text)
    attached = ""
    if part is not None:
        quote = " ".join(part["quote"].split())
        attached = f"\n\nAttached part of the page ({part['target']})" + (f': "{quote}"' if quote else ", which shows no text")
        if part["detail"]:
            attached += f"\nHow to find it: {part['detail']}"
    if compared_on:
        attached += f"\n\n{COMPARE_NOTE}"
    provider, options = start_options(conn, start["provider"], {key: start.get(key) for key in START_OPTION_KEYS})
    kept = {"provider": provider, **(options or dict.fromkeys(START_OPTION_KEYS))}
    now = db.now_iso()
    with db.transaction(conn):
        item_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM items").fetchone()[0]
        conn.execute(
            "INSERT INTO items (id, key, title, summary, todo, fire_and_forget, user_fields, pinned_at, created_at,"
            " updated_at, updated_by, compared_on) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 'user', ?)",
            (item_id, f"todo-{item_id}", title, text + attached, int(fire_and_forget), json.dumps(["summary"]),
             now if pinned else None, now, now, compared_on),
        )
        if any(kept.values()):
            conn.execute("UPDATE items SET start_options = ? WHERE id = ?", (json.dumps(kept), item_id))
        if priority is not None:
            conn.execute(
                "UPDATE items SET priority = ?, user_fields = ? WHERE id = ?",
                (priority, json.dumps(["summary", "priority"]), item_id),
            )
        if len(text) > ADD_SUMMARY_CHARS:
            html = _text_page(text)
            stored, payloads = page_blobs.prepared(conn, html)
            page_id = conn.execute(
                "INSERT INTO item_pages (item_id, title, html, size, created_at, updated_at, added_by)"
                " VALUES (?, ?, ?, ?, ?, ?, 'user')",
                (item_id, ADD_PAGE_TITLE, stored, _page_size(html), now, now),
            ).lastrowid
            page_blobs.keep(conn, page_id, payloads)  # ty: ignore[invalid-argument-type]
            summary = (
                f"{_clip_at_break(text, ADD_SUMMARY_CHARS)}…\n\n[The text continues on this item's page"
                f' "{ADD_PAGE_TITLE}", {len(text):,} characters in all. Read it with `cockpit page get {page_id}'
                ' --out FILE`.]'
            )
            conn.execute("UPDATE items SET summary = ? WHERE id = ?", (summary + attached, item_id))
        patterns.record(conn, "item.added", "user", item_id, None, None, {})
        item: dict[str, Any] = _on_board(get_item(conn, item_id), {}, set(), set(), set(), set(), set(), {}, untriaged_ids(conn), {}) | {"step_sessions": [], "related_sessions": [], "stalled_since": None, "ended": None, "off_all_work": False}
        item |= work_group(item, {}, {}, False, "", None, datetime.now(UTC), None, True)
        item["activity"] = "Agent starting"
        refs = mention_refs(conn)
        item |= {"summary_html": mentions_html(item["summary"], refs), "agent_summary_html": mentions_html(item["agent_summary"], refs)}
        return _with_attachments(conn, [item])[0]


# What each to-do of a text run on several models (SPEC SESSION-31) tells its session, in the user's words.
COMPARE_NOTE = (
    "(multiple agents are working on this with the exact same initial prompt, this is done to compare the results"
    " or see different directions, do not look at the other agent's result, instead work independently and do not"
    " merge or touch shared components until the user says so)"
)
# How many more models Add's "Also on" pick runs the same text on, besides the main pick.
ADD_ALSO_MAX = 3


def model_label(conn: sqlite3.Connection, provider: str | None, model: str | None) -> str:
    """What the page calls the model a session with these picks runs on: the model's label, or the agent's name
    for an agent's own default model (an ACP agent's "default")."""
    runs = provider or config.setup().default_provider
    models = db.session_models(conn, runs)
    chosen = model or models[0][0]
    if chosen == "default":
        return config.PROVIDER_NAMES[runs]
    return dict(models)[chosen]


def add_on_models(
    conn: sqlite3.Connection, text: str, part: dict[str, str] | None, pinned: bool,
    starts: list[dict[str, str | None]], fire_and_forget: bool, priority: str | None,
) -> dict[str, Any]:
    """The user runs the same text on several models from Add (SPEC SESSION-31): one to-do per pick in `starts`,
    the main pick first, each as `add_item` makes it with its own start picks, its model's label at the start of
    its title and COMPARE_NOTE at the end of its text. Two picks on one model are refused. Returns the first
    to-do as `state.items` shows it, with the others in `also`."""
    if not 2 <= len(starts) <= 1 + ADD_ALSO_MAX:
        raise Invalid(f"a text runs on 2 to {1 + ADD_ALSO_MAX} models")
    runs = []
    for start in starts:
        start_options(conn, start["provider"], {key: start.get(key) for key in START_OPTION_KEYS})
        provider = start["provider"] or config.setup().default_provider
        runs.append((provider, start.get("model") or db.session_models(conn, provider)[0][0]))
    if len(set(runs)) < len(runs):
        raise Invalid("the same model is picked twice")
    with db.transaction(conn):
        items = [
            add_item(conn, text, part, pinned, start, fire_and_forget, priority,
                     model_label(conn, start["provider"], start.get("model")))
            for start in starts
        ]
    return items[0] | {"also": items[1:]}


def fork(
    conn: sqlite3.Connection, item_id: int, session_id: str, cwd: str, text: str, checkouts_dir: Path
) -> dict[str, Any]:
    """Fork (SPEC MSG-11): the user starts a new line of work from the conversation of item `item_id`'s session
    `session_id`, which works in `cwd`. The words become a to-do item, as Add makes one (`add_item`), on the same
    project; its session starts as a writable fork of that session (delivery.Deliverer._fork). Nothing goes back
    to the first session, and the step the user wrote on stays as it was. The fork runs on the first session's
    model and effort, which the delivery records on the message once it reads them. Returns the item
    and the queued message that starts the fork."""
    with db.transaction(conn):
        project = get_item(conn, item_id)["project"]
        item = add_item(conn, text, None, False, dict.fromkeys(("provider", *START_OPTION_KEYS)), False, None, None)
        conn.execute("UPDATE items SET project = ? WHERE id = ?", (project, item["id"]))
        message = create_message(
            conn, "user", text, {"item_id": item["id"], "new_cwd": cwd, "fork_of": session_id}, checkouts_dir
        )
    return {"item": item | {"project": project}, "message": message}


def add_more(
    conn: sqlite3.Connection, item_id: int, text: str, images: list[int], files: list[int], checkouts_dir: Path
) -> dict[str, Any]:
    """The user adds words to a to-do they added, such as one sent before they finished writing (SPEC CONTROL-18).
    The words join the end of the item's text and go to its session. While the session is still starting, they
    join its first message, so it reads them together; with no session and no first message, the sweeper starts
    the session on the whole text. A first message still starting its session raises Conflict, as
    `add_follow_up` does. `images` and `files`, ids of images and files the user put on the item with the words, go on
    a message to a running session (SPEC MSG-18); a session that starts reads every image and file on the item.
    Returns the item and the
    message that carries the words, or None."""
    text = text.strip()
    if not text:
        raise Invalid("the words to add are empty")
    with db.transaction(conn):
        item = get_item(conn, item_id)
        if not item["key"].startswith("todo-"):
            raise Invalid(f"item {item_id} is not one you added; write to its session instead")
        conn.execute(
            "UPDATE items SET summary = summary || ?, updated_at = ?, updated_by = 'user' WHERE id = ?",
            (f"\n\n{text}", db.now_iso(), item_id),
        )
        session_id = target_session(conn, item_id, None)
        first = conn.execute(
            "SELECT id FROM messages WHERE item_id = ? AND author = 'user' AND new_cwd IS NOT NULL"
            " AND state IN ('queued', 'sending') ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        if session_id is not None:
            target = {"item_id": item_id, "step_id": None, "session_id": session_id, "new_cwd": None}
            message = create_message(conn, "user", f"More for this to-do:\n\n{text}", target, checkouts_dir)
            message = attach_message_images(conn, message, images)
            message = attach_message_files(conn, message, files)
        elif first is not None:
            message = add_follow_up(conn, first[0], text, checkouts_dir)
        else:
            message = None
        reopen_for_message(conn, item_id)
        patterns.record(conn, "item.added_more", "user", item_id, None, None, {"message_id": message and message["id"]})
    return {"item": get_item(conn, item_id), "message": message}


def _clip_at_break(text: str, limit: int) -> str:
    """The start of `text`, at most `limit` characters, ending at its last line break, or else its last space,
    in the final fifth."""
    start = text[:limit]
    for mark in ("\n", " "):
        cut = start.rfind(mark)
        if cut > limit * 0.8:
            return start[:cut].rstrip()
    return start


def _text_page(text: str) -> str:
    """The user's added text as a page of its own, shown as written."""
    return (
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{ADD_PAGE_TITLE}</title><style>:root{{color-scheme:light dark}}"
        "body{margin:0;padding:16px;background:Canvas;color:CanvasText}"
        "pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.5 ui-monospace,monospace}</style></head>"
        f"<body><pre>{html_escape(text, quote=False)}</pre></body></html>"
    )


def _bare_url(found: str) -> str:
    """A bare address as prose ends it: without the punctuation or markup after it, nor a closing bracket it does
    not open."""
    while True:
        url = found.rstrip(URL_TRAILER)
        for opening, closing in ("()", "[]"):
            if url.endswith(closing) and url.count(closing) > url.count(opening):
                url = url[:-1]
        if url == found:
            return url
        found = url


def _links_in(text: str) -> tuple[tuple[str, str], ...]:
    """The (label, url) of each web link in `text`, in order: a markdown link is labelled by its words, a bare
    address (or a link without words) by the address without its scheme."""
    # Every link holds "://". The state reads many step and message texts on each request, many without a
    # link; kept too, they would push the ones with links out of the cache before the next request reads them again.
    return _links_in_text(text) if "://" in text else ()


@lru_cache(maxsize=4096)
def _links_in_text(text: str) -> tuple[tuple[str, str], ...]:
    text = CODE_SPAN.sub(" ", text)
    found: list[tuple[int, str, str]] = []
    for match in LINKED_URL.finditer(text):
        url = match.group(2)
        found.append((match.start(), " ".join(match.group(1).split()) or url.split("://", 1)[1], url))
    for match in BARE_WEB_URL.finditer(LINKED_URL.sub(lambda linked: " " * len(linked.group(0)), text)):
        url = _bare_url(match.group(0))
        if "://" in url and url.split("://", 1)[1]:
            found.append((match.start(), url.split("://", 1)[1], url))
    return tuple((label, url) for _, label, url in sorted(found))


def _mentioned_links(conn: sqlite3.Connection, item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """The web links written on each item. Each step's (closed steps too), with the step's id and once by address
    per step: its core links, then the links in its text and details. Then those in the user's messages on it (a
    message on a step counts for the item the step is on now), once by address, with a null step id. The card
    lists them under Other without the shown step's own, each address once."""
    mentioned: dict[int, list[dict[str, Any]]] = {item_id: [] for item_id in item_ids}
    seen: set[tuple[int, int | None, str]] = set()

    def add(item_id: int, step_id: int | None, links: Iterable[tuple[str, str]]) -> None:
        for label, url in links:
            if (item_id, step_id, url) not in seen:
                seen.add((item_id, step_id, url))
                mentioned[item_id].append({"label": label, "url": url, "step_id": step_id})

    marks = ", ".join("?" for _ in item_ids)
    for step in conn.execute(
        f"SELECT id, item_id, core_links, body, details FROM steps WHERE item_id IN ({marks}) ORDER BY id", item_ids
    ).fetchall():
        core_links = [] if step["core_links"] == "[]" else json.loads(step["core_links"])
        details = [] if step["details"] == "[]" else json.loads(step["details"])
        add(step["item_id"], step["id"], [(link["label"], link["url"]) for link in core_links])
        for text in [step["body"], *(detail["body"] for detail in details)]:
            add(step["item_id"], step["id"], _links_in(text))
    for message in conn.execute(
        f"SELECT COALESCE(s.item_id, g.item_id) AS item_id, g.text FROM messages g LEFT JOIN steps s ON s.id = g.step_id"
        f" WHERE g.author = 'user' AND COALESCE(s.item_id, g.item_id) IN ({marks}) ORDER BY g.id",
        item_ids,
    ).fetchall():
        add(message["item_id"], None, _links_in(message["text"]))
    return mentioned


def linked_pulls(conn: sqlite3.Connection) -> list[str]:
    """The pull requests the open items link to, as `owner/repo#number`: in their links, the links written on
    them (`_mentioned_links`) and those in their steps' ask and why lines, so the page can draw each by its state
    (SPEC NEXT-66)."""
    items = db.rows(conn.execute("SELECT id, links FROM items WHERE archived = 0 AND stage IS NOT 'done'").fetchall())
    ids = [item["id"] for item in items]
    mentioned = _mentioned_links(conn, ids)
    urls = [link["url"] for item in items for link in item["links"] + mentioned[item["id"]]]
    marks = ", ".join("?" for _ in ids)
    for step in conn.execute(f"SELECT ask, why FROM steps WHERE item_id IN ({marks})", ids).fetchall():
        urls += [url for text in (step["ask"], step["why"] or "") for _, url in _links_in(text)]
    return sorted({ref for url in urls if (ref := github.url_ref(url))})


def _with_attachments(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each item with its images' and pages' metadata in upload order, never their content, the merges into it
    and rewrites of its open steps the user has not acted on since (`item_merges`, `step_changes`), and the links
    written on it (`_mentioned_links`)."""
    images: dict[int, list[dict[str, Any]]] = {item["id"]: [] for item in items}
    pages: dict[int, list[dict[str, Any]]] = {item["id"]: [] for item in items}
    marks = ", ".join("?" for _ in images)
    for image in conn.execute(
        f"SELECT {IMAGE_FIELDS} FROM item_images WHERE item_id IN ({marks}) ORDER BY item_id, id", list(images)
    ).fetchall():
        images[image["item_id"]].append(
            {key: image[key] for key in ("id", "content_type", "size", "created_at", "added_by")}
        )
    for page in conn.execute(
        f"SELECT {PAGE_FIELDS} FROM item_pages WHERE item_id IN ({marks}) ORDER BY item_id, id", list(pages)
    ).fetchall():
        pages[page["item_id"]].append(
            {key: page[key] for key in ("id", "title", "size", "created_at", "updated_at", "added_by")}
        )
    acted = last_user_acts(conn, list(images))
    merges = item_merges(conn, list(images), acted)
    changes = step_changes(conn, list(images), acted)
    mentioned = _mentioned_links(conn, list(images))
    return [
        item | {
            "images": images[item["id"]], "pages": pages[item["id"]], "merges": merges.get(item["id"], []),
            "changes": changes.get(item["id"], []), "mentioned_links": mentioned[item["id"]],
        }
        for item in items
    ]


def _image_info(conn: sqlite3.Connection, image_id: int) -> dict[str, Any]:
    image = db.row(conn.execute(f"SELECT {IMAGE_FIELDS} FROM item_images WHERE id = ?", (image_id,)).fetchone())
    if image is None:
        raise NotFound(f"image {image_id} does not exist")
    return image


def item_image(conn: sqlite3.Connection, image_id: int) -> dict[str, Any]:
    """One image with its bytes in `content`, to serve under its `content_type`."""
    image = db.row(conn.execute("SELECT * FROM item_images WHERE id = ?", (image_id,)).fetchone())
    if image is None:
        raise NotFound(f"image {image_id} does not exist")
    return image


def image_type(content: bytes) -> str | None:
    """The IMAGE_TYPES media type whose first bytes `content` starts with, or None."""
    return next((media_type for media_type, matches in IMAGE_TYPES.items() if matches(content)), None)


def add_item_image(
    conn: sqlite3.Connection, item_id: int, content_type: str, content: bytes, actor: str
) -> dict[str, Any]:
    """The user or an agent attaches an image to an item, e.g. a screenshot or a graph.

    `content_type` is the request's header; its media type must be one of
    IMAGE_TYPES and the bytes must start the way that type does. The image
    records `actor` as `added_by`. Returns its metadata, without the bytes.
    """
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type not in IMAGE_TYPES:
        raise Invalid(
            f"Content-Type {media_type or '(none)'} is not an image type Cockpit keeps; send one of {', '.join(IMAGE_TYPES)}"
        )
    if len(content) > IMAGE_MAX_BYTES:
        raise TooLarge(f"the image is over {IMAGE_MAX_BYTES // (1024 * 1024)} MB, the most Cockpit keeps")
    if not IMAGE_TYPES[media_type](content):
        raise Invalid(f"the body is not an {media_type} file: its first bytes do not match that type")
    with db.transaction(conn):
        refuse_on_merged_item(get_item(conn, item_id), actor)
        # The user's page drawn before a merge uploads to the side task; the message the image goes with lands on the
        # joined one.
        item_id = joined_item(conn, item_id)
        count = conn.execute("SELECT COUNT(*) FROM item_images WHERE item_id = ?", (item_id,)).fetchone()[0]
        if count >= ITEM_IMAGES_MAX:
            full = f"item {item_id} already has {ITEM_IMAGES_MAX} images, the most it holds"
            if actor == "user":
                raise Conflict(f"{full}; remove one first")
            own = [row[0] for row in conn.execute(
                "SELECT id FROM item_images WHERE item_id = ? AND added_by = ? ORDER BY id", (item_id, actor)
            )]
            if not own:
                raise Conflict(f"{full}, and none is yours: an agent removes only the images it added")
            raise Conflict(
                f"{full}. Remove one you added first with `cockpit image remove ID` under the same --as name;"
                f" yours on it are {', '.join(map(str, own))}"
            )
        cursor = conn.execute(
            "INSERT INTO item_images (item_id, content_type, size, content, created_at, added_by)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, media_type, len(content), content, db.now_iso(), actor),
        )
        patterns.record(conn, "item.image_added", actor, item_id, None, None, {"image_id": cursor.lastrowid})
        return _image_info(conn, cursor.lastrowid)  # ty: ignore[invalid-argument-type]


def remove_item_image(conn: sqlite3.Connection, image_id: int, actor: str) -> dict[str, Any]:
    """The user removes any image from an item; an agent only one it added. Returns the removed image's metadata."""
    with db.transaction(conn):
        image = _image_info(conn, image_id)
        if actor != "user" and image["added_by"] != actor:
            raise Forbidden(
                f"image {image_id} was added by {image['added_by']}; an agent can remove only images it added"
            )
        conn.execute("DELETE FROM item_images WHERE id = ?", (image_id,))
        patterns.record(conn, "item.image_removed", actor, image["item_id"], None, None, {"image_id": image_id})
    return image


def file_name(name: str) -> str:
    """`name` as the name of a file in its own folder: its last path part, with each character other than an ASCII
    letter, digit, space, dot, dash or underscore as _, and no leading dots, which would hide it or climb a folder."""
    safe = re.sub(r"[^A-Za-z0-9 ._-]", "_", name.replace("\\", "/").rsplit("/", 1)[-1]).lstrip(". ").rstrip()
    if not safe:
        raise Invalid("the file needs a name, such as build-logs.zip")
    if len(safe) > FILE_NAME_MAX:
        raise Invalid(f"the file's name is over {FILE_NAME_MAX} characters; rename it shorter")
    return safe


def add_item_file(
    conn: sqlite3.Connection, item_id: int, name: str, content_type: str, upload: Path, files_dir: Path, actor: str
) -> dict[str, Any]:
    """The user or an agent puts a file of any kind on an item, to send it with a message (SPEC MSG-18).

    `upload` is the request's body, already on disk in `files_dir`; it moves to `files_dir`/ID/`name` (`file_name`),
    a folder of its own, so files with the same name stay apart. `content_type` is the request's header, kept
    only to describe the file. Returns its metadata, with the path the session reads it at.
    """
    safe = file_name(name)
    size = upload.stat().st_size
    if size > FILE_MAX_BYTES:
        raise TooLarge(f"the file is over {FILE_MAX_BYTES // (1024 * 1024)} MB, the most Cockpit keeps")
    # A browser sends no type for a file it does not know, which HTTP reads as plain bytes.
    media_type = content_type.split(";", 1)[0].strip().lower() or "application/octet-stream"
    with db.transaction(conn):
        refuse_on_merged_item(get_item(conn, item_id), actor)
        # The user's page drawn before a merge uploads to the side task; the message the file goes with lands on the
        # joined one.
        item_id = joined_item(conn, item_id)
        file_id = conn.execute(
            "INSERT INTO item_files (item_id, name, size, content_type, path, created_at, added_by)"
            " VALUES (?, ?, ?, ?, '', ?, ?)",
            (item_id, safe, size, media_type, db.now_iso(), actor),
        ).lastrowid
        patterns.record(conn, "item.file_added", actor, item_id, None, None, {"file_id": file_id})
        # A rolled-back upload can leave a folder whose id the next upload gets again.
        folder = files_dir / str(file_id)
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / safe
        upload.replace(path)
        conn.execute("UPDATE item_files SET path = ? WHERE id = ?", (str(path), file_id))
        return _file_info(conn, file_id)  # ty: ignore[invalid-argument-type]


def _file_info(conn: sqlite3.Connection, file_id: int) -> dict[str, Any]:
    found = db.row(conn.execute(f"SELECT {FILE_FIELDS} FROM item_files WHERE id = ?", (file_id,)).fetchone())
    if found is None:
        raise NotFound(f"file {file_id} does not exist")
    return found


def set_item_cover(conn: sqlite3.Connection, image_id: int, actor: str) -> dict[str, Any]:
    """Make one of an item's images the picture across the top of its cards (SPEC NEXT-68). It replaces the picture the
    item had; whether the user hid the item's picture stays as they left it. Returns the item's id and its cover."""
    with db.transaction(conn):
        image = _image_info(conn, image_id)
        conn.execute("UPDATE items SET cover_image_id = ? WHERE id = ?", (image_id, image["item_id"]))
        patterns.record(conn, "item.cover_set", actor, image["item_id"], None, None, {"image_id": image_id})
    return {"item_id": image["item_id"], "cover_image_id": image_id}


def _page_people(conn: sqlite3.Connection, page_ids: list[int]) -> dict[int, list[str]]:
    """Each page's list of people (SPEC API-7), in the order they were added."""
    people: dict[int, list[str]] = {page_id: [] for page_id in page_ids}
    if page_ids:
        marks = ", ".join("?" for _ in page_ids)
        for page_id, email in conn.execute(
            f"SELECT page_id, email FROM item_page_people WHERE page_id IN ({marks}) ORDER BY added_at, email", page_ids
        ).fetchall():
            people[page_id].append(email)
    return people


def _page_info(conn: sqlite3.Connection, page_id: int) -> dict[str, Any]:
    page = db.row(conn.execute(f"SELECT {PAGE_FIELDS} FROM item_pages WHERE id = ?", (page_id,)).fetchone())
    if page is None:
        raise NotFound(f"page {page_id} does not exist")
    return page | {"people": _page_people(conn, [page_id])[page_id]}


def item_page(conn: sqlite3.Connection, page_id: int) -> dict[str, Any]:
    """One page with its HTML in `html`."""
    page = db.row(conn.execute("SELECT * FROM item_pages WHERE id = ?", (page_id,)).fetchone())
    if page is None:
        raise NotFound(f"page {page_id} does not exist")
    return page | {"html": page_blobs.restored(conn, page_id, page["html"])}


def on_all_work(item: dict[str, Any], now: datetime) -> bool:
    """Whether All work shows the item: open, or done in the last DONE_RECENT_DAYS, or pinned however long ago it
    was done (SPEC CONTROL-13). A later put on a done item moves its `updated_at`, not when it was done."""
    if item["archived"]:
        return False
    done_at = item["done_at"] or item["updated_at"]
    return item["stage"] != "done" or done_at >= _iso(now - timedelta(days=DONE_RECENT_DAYS)) or bool(item["pinned_at"])


CLOSED_FOUND_MAX = 50


# A search word that names an item by its id, as a mention's link searches for it (UI-74).
ITEM_ID_WORD = re.compile(r"#\d+")


def find_closed(conn: sqlite3.Connection, query: str, now: datetime) -> list[dict[str, Any]]:
    """The closed items whose title, summary, key or project hold every word of `query` (a leading # selects an item ID), for search with Include
    closed (SPEC VIEW-21): archived ones, and done ones All work no longer shows, the latest change first, at most
    CLOSED_FOUND_MAX. Each in the shape of Finished this week's entries (`_closed_recently`), with `ended` for a
    done one, so the page shows how it ended the same way."""
    words = query.lower().split()
    if not words:
        return []
    text = "lower(title || ' ' || summary || ' ' || agent_summary || ' ' || key || ' ' || project)"

    def matching(word: str) -> str:
        return "'#' || id = ?" if ITEM_ID_WORD.fullmatch(word) else f"instr({text}, ?) > 0"

    rows = db.rows(conn.execute(
        "SELECT id, key, title, project, stage, merged_into, archived, archived_at, archived_by, updated_at, updated_by, pinned_at, done_at FROM items"
        f" WHERE (archived = 1 OR stage = 'done') AND {' AND '.join(map(matching, words))}"
        " ORDER BY updated_at DESC, id DESC",
        words,
    ).fetchall())
    found = [row for row in rows if not on_all_work(row, now)][:CLOSED_FOUND_MAX]
    ended = how_done(conn, [row["id"] for row in found if not row["archived"]])
    return [
        {
            "id": row["id"], "key": row["key"], "title": row["title"], "project": row["project"], "stage": row["stage"],
            "merged_into": row["merged_into"], "action": "archived" if row["archived"] else "stage done",
            "closed_at": row["archived_at"] if row["archived"] else row["done_at"] or row["updated_at"],
            "closed_by": row["archived_by"] if row["archived"] else row["updated_by"], "note": "", "ended": ended.get(row["id"]),
            "done_at": row["done_at"], "updated_at": row["updated_at"],
        }
        for row in found
    ]


def all_pages(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """Every shared page with its item's title, stage and state, last changed first, for the Pages tab (SPEC API-4).
    `item_on_board` says whether All work shows the item, so the tab links to it only then; `item_has_session` whether
    comments can go to the item's session; `answered_at` when a visitor last saved answers, or None. Metadata only,
    never the HTML."""
    # Each table row holds its HTML before these columns, so reading them from the table walks every page's HTML.
    pages = db.rows(conn.execute(
        "SELECT p.id, p.title, p.size, p.created_at, p.updated_at, p.revision, p.added_by, p.public_token, p.access, p.item_id,"
        " i.title AS item_title, i.project AS item_project, i.stage AS item_stage, i.archived AS item_archived, i.sessions != '[]' AS item_has_session,"
        " i.updated_at AS item_updated_at, i.done_at AS item_done_at, i.pinned_at AS item_pinned_at,"
        " (SELECT MAX(saved_at) FROM page_answers a WHERE a.page_id = p.id) AS answered_at"
        " FROM item_pages p INDEXED BY item_pages_metadata JOIN items i ON i.id = p.item_id ORDER BY p.updated_at DESC, p.id DESC"
    ).fetchall())
    people = _page_people(conn, [page["id"] for page in pages])
    for page in pages:
        page["people"] = people[page["id"]]
        item = {"archived": page["item_archived"], "stage": page["item_stage"], "updated_at": page.pop("item_updated_at"),
                "done_at": page.pop("item_done_at"), "pinned_at": page.pop("item_pinned_at")}
        page["item_on_board"] = on_all_work(item, now)
        page["item_has_session"] = bool(page["item_has_session"])
    return pages


def _page_size(html: str) -> int:
    size = len(html.encode())
    if size > PAGE_MAX_BYTES:
        raise TooLarge(f"the page is over {PAGE_MAX_BYTES // (1024 * 1024)} MB, the most Cockpit keeps")
    return size


def add_item_page(conn: sqlite3.Connection, item_id: int, title: str, html: str, actor: str) -> dict[str, Any]:
    """An agent or the user shares an HTML page on an item, e.g. a report or a plain-words explainer (SPEC API-3).
    Returns the page's metadata."""
    size = _page_size(html)
    stored, payloads = page_blobs.prepared(conn, html)
    with db.transaction(conn):
        get_item(conn, item_id)
        count = conn.execute("SELECT COUNT(*) FROM item_pages WHERE item_id = ?", (item_id,)).fetchone()[0]
        if count >= ITEM_PAGES_MAX:
            raise Conflict(
                f"item {item_id} already has {ITEM_PAGES_MAX} pages, the most it holds; update or remove one first"
            )
        now = db.now_iso()
        cursor = conn.execute(
            "INSERT INTO item_pages (item_id, title, html, size, created_at, updated_at, added_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item_id, title, stored, size, now, now, actor),
        )
        page_blobs.keep(conn, cursor.lastrowid, payloads)  # ty: ignore[invalid-argument-type]
        patterns.record(conn, "item.page_added", actor, item_id, None, None, {"page_id": cursor.lastrowid})
        return _page_info(conn, cursor.lastrowid)  # ty: ignore[invalid-argument-type]


def _check_page_owner(page: dict[str, Any], actor: str, verb: str) -> None:
    if actor != "user" and page["added_by"] != actor:
        raise Forbidden(f"page {page['id']} was added by {page['added_by']}; an agent can {verb} only pages it added")


def update_item_page(conn: sqlite3.Connection, page_id: int, title: str, html: str, actor: str) -> dict[str, Any]:
    """The agent that added a page replaces its title and HTML; the page keeps its id, so links to it stay good."""
    size = _page_size(html)
    stored, payloads = page_blobs.prepared(conn, html)
    with db.transaction(conn):
        page = _page_info(conn, page_id)
        _check_page_owner(page, actor, "update")
        # The user read this version before making it public; an agent can't change what strangers see.
        if page["access"] != "me" and actor != "user":
            raise Conflict(f"page {page_id} is shared, so only {user_name()} can change it. Stop sharing it first with"
                           " `cockpit page unpublish`; they share it again after reading the new version")
        conn.execute(
            "UPDATE item_pages SET title = ?, html = ?, size = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
            (title, stored, size, db.now_iso(), page_id),
        )
        page_blobs.keep(conn, page_id, payloads)
        patterns.record(conn, "item.page_updated", actor, page["item_id"], None, None, {"page_id": page_id})
        return _page_info(conn, page_id)


def remove_item_page(conn: sqlite3.Connection, page_id: int, actor: str) -> dict[str, Any]:
    """The user removes any page from an item; an agent only one it added. Returns the removed page's metadata."""
    with db.durable_transaction(conn):
        page = _page_info(conn, page_id)
        _check_page_owner(page, actor, "remove")
        conn.execute("DELETE FROM item_page_people WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM item_pages WHERE id = ?", (page_id,))
        patterns.record(conn, "item.page_removed", actor, page["item_id"], None, None, {"page_id": page_id})
    return page | {"public_token": None, "access": "me", "people": []}


def _clean_people(people: list[str]) -> list[str]:
    """The list as the user typed it, lowercased, each address once however Gmail spells it."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for typed in people:
        email = typed.strip().lower()
        if PAGE_PERSON.fullmatch(email) is None:
            raise Invalid(f"{typed[:80]!r} is not an email address")
        if auth.canonical_email(email) not in seen:
            seen.add(auth.canonical_email(email))
            cleaned.append(email)
    if len(cleaned) > PAGE_PEOPLE_MAX:
        raise Invalid(f"a page is shared with at most {PAGE_PEOPLE_MAX} people")
    return cleaned


def set_page_sharing(conn: sqlite3.Connection, page_id: int, access: str, revision: int | None,
                     people: list[str] | None, seen: tuple[str, list[str]] | None, actor: str) -> dict[str, Any]:
    """Choose who can open a page at its link (SPEC API-5, API-7, API-8): only the user ('me'), the people on its list
    once they sign in with Google ('people'), or anyone with the link ('anyone'). Sharing needs the version the user is
    looking at. The link's secret token outlives a return to 'me', so sharing again brings back links already sent;
    the list outlives other choices, so choosing 'people' again brings it back. `people`, when given, replaces the list.
    `seen`, when given, is the access and list the change started from: a change from an older copy is refused, so it
    can't let back in someone just removed, unless it is already in effect, as when a page sends it again.
    Only the user shares; an agent may only stop sharing."""
    if access not in PAGE_ACCESS:
        raise Invalid(f"access is one of {', '.join(PAGE_ACCESS)}")
    if actor != "user" and (access != "me" or people is not None):
        raise Forbidden(f"only {user_name()} shares a page or changes who it is shared with")
    with db.durable_transaction(conn):
        page = _page_info(conn, page_id)
        if access != "me" and page["revision"] != revision:
            raise Conflict(f"page {page_id} changed since it was opened; read the new version before sharing it")
        listed = page["people"] if people is None else _clean_people(people)
        now_open = (page["access"], set(page["people"]))
        if seen is not None and (seen[0], set(seen[1])) != now_open and (access, set(listed)) != now_open:
            raise Conflict("who can open it changed meanwhile, in another tab or here. Look again and redo the change")
        if access == "people" and not listed:
            raise Invalid("add someone's email address to share the page with specific people")
        if listed != page["people"]:
            now = db.now_iso()
            conn.execute("DELETE FROM item_page_people WHERE page_id = ?", (page_id,))
            conn.executemany("INSERT INTO item_page_people (page_id, email, added_at) VALUES (?, ?, ?)",
                             [(page_id, email, now) for email in listed])
            patterns.record(conn, "item.page_people_changed", actor, page["item_id"], None, None,
                            {"page_id": page_id, "people": len(listed)})
        if access != page["access"]:
            conn.execute("UPDATE item_pages SET access = ?, public_token = COALESCE(public_token, ?) WHERE id = ?",
                         (access, secrets.token_urlsafe(32), page_id))
            patterns.record(conn, "item.page_shared" if access != "me" else "item.page_unshared", actor,
                            page["item_id"], None, None, {"page_id": page_id, "access": access})
        return _page_info(conn, page_id)


def renew_public_link(conn: sqlite3.Connection, page_id: int, actor: str) -> dict[str, Any]:
    """Give a page a new secret link, so the old one stops working for good, such as one that reached the wrong person.
    A shared page stays shared at the new link; a page shared only with the user gets it when shared again. A page
    never shared has no link to replace."""
    with db.durable_transaction(conn):
        page = _page_info(conn, page_id)
        if not page["public_token"]:
            return page
        conn.execute("UPDATE item_pages SET public_token = ? WHERE id = ?", (secrets.token_urlsafe(32), page_id))
        patterns.record(conn, "item.page_link_renewed", actor, page["item_id"], None, None, {"page_id": page_id})
        return _page_info(conn, page_id)


def shared_page(conn: sqlite3.Connection, token: str) -> dict[str, Any] | None:
    """The HTML, access and list of the shared page with this token, and nothing else about it; None for any other
    token, and for a page shared only with the user."""
    found = conn.execute(
        "SELECT id, html, access FROM item_pages WHERE public_token = ? AND access != 'me'", (token,)
    ).fetchone()
    if found is None:
        return None
    return {"id": found["id"], "html": page_blobs.restored(conn, found["id"], found["html"]), "access": found["access"],
            "people": _page_people(conn, [found["id"]])[found["id"]]}


def shared_page_access(conn: sqlite3.Connection, token: str) -> dict[str, Any] | None:
    """The id, access and list of the shared page with this token, without its HTML; None as for `shared_page`."""
    found = conn.execute(
        "SELECT id, access FROM item_pages WHERE public_token = ? AND access != 'me'", (token,)
    ).fetchone()
    if found is None:
        return None
    return {"id": found["id"], "access": found["access"], "people": _page_people(conn, [found["id"]])[found["id"]]}


# What a page shared with specific people saves for each visitor (SPEC API-9): one JSON value per visitor, the latest
# save replacing the one before. Visitors wrote it, so it is data handed back to the page and the user, never an
# instruction to a session.
PAGE_ANSWER_MAX = 65536
# How many arrays and objects saved answers may nest, so every reader can hand them back.
PAGE_ANSWER_DEPTH = 32


def page_answers(conn: sqlite3.Connection, page_id: int) -> list[dict[str, Any]]:
    """Each visitor's saved answers on a page, by canonical address, the earliest save first."""
    _page_info(conn, page_id)
    return db.rows(conn.execute(
        "SELECT email, data, saved_at FROM page_answers WHERE page_id = ? ORDER BY saved_at, email", (page_id,)
    ).fetchall())


def page_answer(conn: sqlite3.Connection, page_id: int, email: str) -> Any:
    """What this visitor (a canonical address) last saved on a page, or None when they saved nothing."""
    found = conn.execute("SELECT data FROM page_answers WHERE page_id = ? AND email = ?", (page_id, email)).fetchone()
    return None if found is None else json.loads(found["data"])


def page_answer_text(data: Any) -> str:
    """`data`, a visitor's answers, as the JSON text `save_page_answer` keeps, with everything outside ASCII escaped."""
    pending = [(data, 1)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, dict | list):
            if depth > PAGE_ANSWER_DEPTH:
                raise Invalid(f"saved answers nest at most {PAGE_ANSWER_DEPTH} arrays and objects deep")
            pending.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
        # Python keeps a whole number past a double's range exact; a page's script reads the largest double or Infinity.
        elif isinstance(value, int | float) and not -sys.float_info.max <= value <= sys.float_info.max:
            raise Invalid("saved answers hold only numbers in the range of a double")
    text = json.dumps(data, allow_nan=False)
    if len(text) > PAGE_ANSWER_MAX:
        raise TooLarge(f"saved answers hold at most {PAGE_ANSWER_MAX} characters of JSON")
    return text


def save_page_answer(conn: sqlite3.Connection, page_id: int, email: str, text: str) -> str:
    """Keep `text`, from `page_answer_text`, as this visitor's (a canonical address) answers on a page in place of what
    they saved before. Returns when it was saved."""
    saved_at = db.now_iso()
    conn.execute(
        "INSERT INTO page_answers (page_id, email, data, saved_at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (page_id, email) DO UPDATE SET data = excluded.data, saved_at = excluded.saved_at",
        (page_id, email, text, saved_at),
    )
    return saved_at


PAGE_COMMENT_CHARS = 4000

# A page comment's step takes new comments while the user still answers it: open, and not with an agent.
STEP_TAKES_COMMENTS = "s.status = 'open' AND s.withdrawn_at IS NULL AND s.handoff_message_id IS NULL"


def page_comments(conn: sqlite3.Connection, page_id: int) -> list[dict[str, Any]]:
    """Every comment the user left on a page (SPEC NEXT-38), oldest first. `step_open` says whether an unsent
    comment's step still takes it; one whose step closed goes only with Add as new item."""
    _page_info(conn, page_id)
    return db.rows(conn.execute(
        f"SELECT c.*, COALESCE({STEP_TAKES_COMMENTS}, 0) AS step_open FROM page_comments c"
        " LEFT JOIN steps s ON s.id = c.step_id WHERE c.page_id = ? ORDER BY c.id",
        (page_id,),
    ).fetchall())


def unsent_step_comments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The unsent page comments waiting for the user's answer to an open step, with their page's title, for the
    step cards: those comments go with the answer (SPEC NEXT-38)."""
    return db.rows(conn.execute(
        "SELECT c.id, c.page_id, c.step_id, c.anchor, c.text, p.title AS page_title FROM page_comments c"
        f" JOIN item_pages p ON p.id = c.page_id JOIN steps s ON s.id = c.step_id"
        f" WHERE c.state = 'unsent' AND {STEP_TAKES_COMMENTS} ORDER BY c.id"
    ).fetchall())


def add_page_comment(
    conn: sqlite3.Connection, page_id: int, revision: int, step_id: int | None, anchor: dict[str, Any], text: str
) -> dict[str, Any]:
    """The user comments on words or a part of a page's `revision`, the one their screen shows (SPEC NEXT-38). With
    `step_id` the comment waits to go with the answer to that step, which must still take it."""
    text = text.strip()
    if not text:
        raise Invalid("the comment is empty")
    with db.transaction(conn):
        page = _page_info(conn, page_id)
        if page["revision"] != revision:
            raise Conflict(f"page {page_id} changed since it was opened; it shows the new version now")
        if step_id is not None:
            check_open_for_hand_off(get_step(conn, step_id))
        now = db.now_iso()
        cursor = conn.execute(
            "INSERT INTO page_comments (page_id, revision, step_id, anchor, text, state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'unsent', ?, ?)",
            (page_id, revision, step_id, json.dumps(anchor), text, now, now),
        )
        return _page_comment(conn, cursor.lastrowid)  # ty: ignore[invalid-argument-type]


def _page_comment(conn: sqlite3.Connection, comment_id: int) -> dict[str, Any]:
    comment = db.row(conn.execute(
        f"SELECT c.*, COALESCE({STEP_TAKES_COMMENTS}, 0) AS step_open FROM page_comments c"
        " LEFT JOIN steps s ON s.id = c.step_id WHERE c.id = ?",
        (comment_id,),
    ).fetchone())
    if comment is None:
        raise NotFound(f"page comment {comment_id} does not exist")
    return comment


def remove_page_comment(conn: sqlite3.Connection, comment_id: int) -> dict[str, Any]:
    """The user deletes a comment that has not gone anywhere yet. Returns it."""
    with db.transaction(conn):
        comment = _page_comment(conn, comment_id)
        if comment["state"] != "unsent":
            raise Conflict(f"page comment {comment_id} was already {comment['state']}; it stays")
        conn.execute("DELETE FROM page_comments WHERE id = ?", (comment_id,))
    return comment


# The line that follows the user's words in a hand-off carrying page comments: "Sam's 2 page comments on this step:".
COMMENTS_HEADER_END = "on this step:"


def _own_words(message: dict[str, Any]) -> str:
    """A hand-off message's text without the page comments and choices `hand_off` added after the user's words
    (`page_answers`): what Take back puts back in the reply box, as the comments and choices themselves wait again,
    and where Add more joins its words (SPEC NEXT-38, NEXT-48)."""
    added = message["page_answers"]
    text = message["text"]
    if not added or not text.endswith(added):
        return text
    return text[: len(text) - len(added)].removesuffix("\n\n")


def _one_line(text: str) -> str:
    """A page's title, words or path on one line. The page's scripts can propose anything, and an agent names the
    title, so none can start a line that passes for a sender header in a message."""
    return " ".join(text.split())


def _comment_lines(conn: sqlite3.Connection, comments: list[dict[str, Any]]) -> str:
    """Page comments as text a session reads: per page its title, id and version, then each comment on its words
    or part and the headings they stand under, numbered."""
    pages: dict[int, list[dict[str, Any]]] = {}
    for comment in comments:
        pages.setdefault(comment["page_id"], []).append(comment)
    blocks = []
    for page_id, on_page in pages.items():
        page = _page_info(conn, page_id)
        title = _one_line(page["title"])
        lines = [
            f'On the page "{title}" (page {page_id}, version {page["revision"]};'
            f" `cockpit page get {page_id} --out FILE` saves it):"
        ]
        for number, comment in enumerate(on_page, 1):
            anchor = comment["anchor"]
            if anchor["kind"] == "text":
                on = f'the words "{_one_line(anchor["quote"])}"'
            else:
                shown = _clip(_one_line(anchor["text"]), 200)
                on = f"the part `{_one_line(anchor['path'])}`" + (f' showing "{shown}"' if shown else "")
            # Comments saved before the page's headings were recorded with them have none.
            headings = [_one_line(heading) for heading in anchor.get("headings", [])]
            under = [heading for heading in headings if heading and heading != title]
            if under:
                on += f', under "{" › ".join(under)}"'
            older = f" (left on version {comment['revision']})" if comment["revision"] != page["revision"] else ""
            lines.append(f"{number}. On {on}{older}: {comment['text']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def add_page_comments_item(conn: sqlite3.Connection, page_id: int, comment_ids: list[int]) -> dict[str, Any]:
    """Add as new item (SPEC NEXT-38): the user opens unsent comments on a page as a to-do of its own, as Add does.
    The comments are marked added to the item in the same transaction. Returns the item as `add_item` does."""
    if not comment_ids:
        raise Invalid("no page comments given")
    with db.transaction(conn):
        page = _page_info(conn, page_id)
        comments = [_page_comment(conn, comment_id) for comment_id in dict.fromkeys(comment_ids)]
        for comment in comments:
            if comment["page_id"] != page_id:
                raise Invalid(f"page comment {comment['id']} is on page {comment['page_id']}, not page {page_id}")
            if comment["state"] != "unsent":
                raise Conflict(f"page comment {comment['id']} was already {comment['state']}")
        body = (
            f'Comments on the page "{_one_line(page["title"])}"\n\n'
            f"{user_name()} chose to open these page comments as a separate item.\n\n{_comment_lines(conn, comments)}"
        )
        item = add_item(conn, body, None, False, {"provider": None, **dict.fromkeys(START_OPTION_KEYS)}, False, None, None)
        conn.execute(
            f"UPDATE page_comments SET state = 'added', item_id = ?, updated_at = ?"
            f" WHERE id IN ({','.join('?' * len(comments))})",
            (item["id"], db.now_iso(), *[comment["id"] for comment in comments]),
        )
    return item


def send_page_comments(
    conn: sqlite3.Connection, page_id: int, comment_ids: list[int], text: str, checkouts_dir: Path
) -> dict[str, Any]:
    """Send to the item's session (SPEC NEXT-38): unsent comments on a page that no open step takes go, after the
    user's words, as a message to the primary session of the page's item, and are marked sent in the same
    transaction. Returns the queued message."""
    if not comment_ids:
        raise Invalid("no page comments given")
    with db.transaction(conn):
        page = _page_info(conn, page_id)
        comments = [_page_comment(conn, comment_id) for comment_id in dict.fromkeys(comment_ids)]
        for comment in comments:
            if comment["page_id"] != page_id:
                raise Invalid(f"page comment {comment['id']} is on page {comment['page_id']}, not page {page_id}")
            if comment["state"] != "unsent":
                raise Conflict(f"page comment {comment['id']} was already {comment['state']}")
            if comment["step_open"]:
                raise Conflict(f"page comment {comment['id']} goes with step {comment['step_id']}'s answer")
        count = f"{len(comments)} page comment{'s' if len(comments) > 1 else ''}"
        body = "\n\n".join(part for part in (text.strip(), f"{user_name()}'s {count}:", _comment_lines(conn, comments)) if part)
        target = {"item_id": page["item_id"], "step_id": None, "session_id": None, "new_cwd": None}
        message = create_message(conn, "user", body, target, checkouts_dir)
        reopened = reopen_for_message(conn, page["item_id"])
        conn.execute(
            f"UPDATE page_comments SET state = 'sent', message_id = ?, updated_at = ?"
            f" WHERE id IN ({','.join('?' * len(comments))})",
            (message["id"], db.now_iso(), *[comment["id"] for comment in comments]),
        )
    return message | {"reopened": reopened}


# Choices on shared pages (SPEC NEXT-48): a page's named form controls (radio buttons, checkboxes, selects, text
# boxes) are choices the user makes on the page. Each is saved as the user makes it, and the session reads them with
# `cockpit page choices`; a choice made while a step had the page open also goes with the user's next answer to it.
CHOICE_NAME_MAX = 200
CHOICE_VALUE_MAX = 2000
CHOICE_VALUES_MAX = 100
CHOICES_PER_PAGE_MAX = 200
# The line that follows the user's words and page comments in a hand-off carrying choices.
CHOICES_HEADER_END = "on this item's pages:"
# A choice the user cleared, as a session reads it.
CLEARED_CHOICE = "(cleared: nothing chosen)"


def page_choices(conn: sqlite3.Connection, page_id: int) -> list[dict[str, Any]]:
    """The user's choices on a page, by control name (SPEC NEXT-48). `sent` says whether the choice went with an
    answer as it stands now."""
    _page_info(conn, page_id)
    return [
        choice | {"sent": choice["message_id"] is not None}
        for choice in db.rows(conn.execute(
            "SELECT * FROM page_choices WHERE page_id = ? ORDER BY name", (page_id,)
        ).fetchall())
    ]


def set_page_choice(
    conn: sqlite3.Connection, page_id: int, name: str, chosen: str | list[str] | None, label: str, step_id: int | None
) -> list[dict[str, Any]]:
    """The user chose on a page (SPEC NEXT-48): `chosen` is the control's value, a list for checkboxes and multiple
    selects, or None (or "" or []) when the user cleared it. A cleared choice is kept as one, so the page shows the
    control cleared when it opens again and the session reads that the user cleared it, where a control the page
    checked or filled in to start with would otherwise come back as it began. With `step_id`, the choice
    goes with the user's next answer to that step, which must still take it; without, the session reads it when it
    asks. Returns the page's choices."""
    name = name.strip()
    if not name or len(name) > CHOICE_NAME_MAX:
        raise Invalid(f"a choice needs a name of 1 to {CHOICE_NAME_MAX} characters")
    values = chosen if isinstance(chosen, list) else [] if chosen is None else [chosen]
    if len(values) > CHOICE_VALUES_MAX or any(len(value) > CHOICE_VALUE_MAX for value in values):
        raise Invalid(f"a choice holds at most {CHOICE_VALUES_MAX} values of {CHOICE_VALUE_MAX} characters")
    label = _clip(_one_line(label), CHOICE_VALUE_MAX)
    if chosen == "":
        chosen = None
    with db.transaction(conn):
        _page_info(conn, page_id)
        if step_id is not None:
            check_open_for_hand_off(get_step(conn, step_id))
        known = conn.execute(
            "SELECT COUNT(*) FROM page_choices WHERE page_id = ? AND name != ?", (page_id, name)
        ).fetchone()[0]
        if known >= CHOICES_PER_PAGE_MAX:
            raise Invalid(f"a page keeps at most {CHOICES_PER_PAGE_MAX} choices")
        conn.execute(
            "INSERT INTO page_choices (page_id, name, chosen, label, step_id, message_id, updated_at)"
            " VALUES (?, ?, ?, ?, ?, NULL, ?) ON CONFLICT (page_id, name) DO UPDATE SET chosen = excluded.chosen,"
            " label = excluded.label, step_id = excluded.step_id, message_id = NULL, updated_at = excluded.updated_at",
            (page_id, name, json.dumps(chosen), "" if chosen in (None, []) else label, step_id, db.now_iso()),
        )
    return page_choices(conn, page_id)


def unsent_step_choices(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The choices waiting to go with the user's answer to an open step, with their page's title, for the step
    cards (SPEC NEXT-48)."""
    return db.rows(conn.execute(
        "SELECT c.page_id, c.name, c.chosen, c.label, c.step_id, p.title AS page_title FROM page_choices c"
        " JOIN item_pages p ON p.id = c.page_id JOIN steps s ON s.id = c.step_id"
        f" WHERE c.message_id IS NULL AND {STEP_TAKES_COMMENTS} ORDER BY c.page_id, c.name"
    ).fetchall())


def _shown_choice(choice: dict[str, Any]) -> str:
    """A choice as a session reads it: its value, and the words its control shows where they say more, or that the
    user cleared it. The page's script sets both, so they stay on one line."""
    chosen = choice["chosen"]
    if chosen in (None, []):
        return CLEARED_CHOICE
    value = _one_line(", ".join(chosen) if isinstance(chosen, list) else chosen)
    label = choice["label"]
    return f"{value} ({label})" if label and label != value else value


def _choice_lines(conn: sqlite3.Connection, choices: list[dict[str, Any]]) -> str:
    """Choices as text a session reads: per page its title and id, then each control's name and value."""
    pages: dict[int, list[dict[str, Any]]] = {}
    for choice in choices:
        pages.setdefault(choice["page_id"], []).append(choice)
    blocks = []
    for page_id, on_page in pages.items():
        page = _page_info(conn, page_id)
        lines = [f'On the page "{_one_line(page["title"])}" (page {page_id}; `cockpit page choices {page_id}` lists them):']
        # The page's author names the controls, so a name can say anything; a line that starts like a sender
        # header is marked as quoted (pattern 8).
        lines += [defused(f"- {_one_line(choice['name'])}: {_shown_choice(choice)}") for choice in on_page]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def refuse_on_closed_item(item: dict[str, Any], actor: str, what: str) -> None:
    """An agent writes no new ask on a task the user finished or closed (SPEC CONTROL-27): a new step there reached
    the user's queue on an item that showed as done, and a stage put reopened it. A step still open on it, such as
    one the user handed over, is still answered on."""
    if not actor.startswith("agent:") or not (item["archived"] or item["stage"] == "done"):
        return
    how = "closed" if item["archived"] else "completed"
    raise Conflict(
        f"Item {item['id']} ({item['title']}) is closed: {user_name()} {how} it. {what} Put the result on a new"
        f" item, or on the item {user_name()} asked on, and link this one there if it helps. Only {user_name()}"
        " reopens a closed item."
    )


# What a refusal names as the session to put a finish step with, when a hand-off's new session has no id yet.
UNKNOWN_HOLDER = "<your session id>"
# Why a handed step whose message is not yet `sent` stays open on shipped work (SPEC STATE-5). A message being sent can
# still go back to waiting, so only `sent` counts as having reached the session. Delivery may have got through all the
# same, so the text says it is unconfirmed, and return is the way out when the state does not move.
UNREACHED = (
    "Cockpit has not confirmed that {user}'s message on step {step} reached its session, so a close or a finish step"
    " waits for now. Read the message when it arrives and do this again; if it failed to send or this refusal keeps"
    ' coming, give the step back with `cockpit step return {step} --note "<your reply>"`.'
)


def _handed_steps(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """The item's open steps that are with an agent, each with the session it is handed to and its message's state,
    `sent` also when an uncertain delivery shows in the session's transcript (confirm_delivery)."""
    steps = db.rows(conn.execute(
        f"SELECT s.id, s.item_id, s.need, s.handoff_message_id, m.session_id, m.state FROM steps s"
        f" JOIN messages m ON m.id = s.handoff_message_id WHERE s.item_id = ? AND {OPEN} ORDER BY s.id",
        (item_id,),
    ).fetchall())
    for step in steps:
        if step["state"] == "failed" and confirm_delivery(conn, get_message(conn, step["handoff_message_id"])):
            step["state"] = "sent"
    return steps


def _asks_anew(conn: sqlite3.Connection, fields: dict[str, Any]) -> bool:
    """Whether the put makes a new ask: its need is free on the item, or its step was withdrawn."""
    existing = conn.execute(
        "SELECT withdrawn_at FROM steps WHERE item_id = ? AND need = ?", (fields["item_id"], fields["need"])
    ).fetchone()
    return existing is None or existing["withdrawn_at"] is not None


def _close_hint(conn: sqlite3.Connection, step: dict[str, Any]) -> str:
    """How the session holding a handed step that is not a finish step closes it, as the refused put's hint says."""
    if _shipped_untended(conn, get_item(conn, step["item_id"]), step["id"]):
        if step["state"] != "sent":
            return ". " + UNREACHED.format(user=user_name(), step=step["id"])
        return (
            f", or when nothing is left for {user_name()} on it, put the item's finish step with session_id"
            f" {step['session_id'] or UNKNOWN_HOLDER}: that one put closes step {step['id']} too"
        )
    return f", or close it when nothing is left for {user_name()} on it"


def last_handed_step(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> int | None:
    """The step that an agent's put of a new finish step closes with it, or None. It is the step the put's session
    holds when closing it alone would be refused for leaving shipped work with no next move (SPEC STATE-5), the one
    case where the session cannot close first and put after. A finish step the user handed over stays answered
    on itself, and another session's step stays with that session. A hand-off still waiting to go stays open too, so
    Take back still works and the user's message is not overtaken; one that started a new session Cockpit could not
    name yet has no holder to compare, so the put's session counts as it."""
    if not actor.startswith("agent:") or not fields.get("session_id") or not rank.finishing(fields):
        return None
    if not _asks_anew(conn, fields):
        return None
    for step in _handed_steps(conn, fields["item_id"]):
        if (
            step["session_id"] in (fields["session_id"], None)
            and step["state"] == "sent"
            and not rank.finishing(step)
            and _shipped_untended(conn, get_item(conn, fields["item_id"]), step["id"])
        ):
            return step["id"]
    return None


def refuse_answer_elsewhere(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> None:
    """An agent's put of a new step on an item while one of its steps is with an agent is refused: the user asked
    on that step, so the answer and any decision that follows go on it. The hint names the step handed to the
    put's session when there is one, else every handed step of the item. A finish step that closes the handed step
    with it (`last_handed_step`) goes through."""
    if actor == "user" or not _asks_anew(conn, fields) or last_handed_step(conn, fields, actor) is not None:
        return
    handed = _handed_steps(conn, fields["item_id"])
    if not handed:
        return
    own = [step for step in handed if fields.get("session_id") and step["session_id"] == fields["session_id"]]
    named = "; ".join(
        f"step {step['id']}: a put on need {step['need']}, then `cockpit step return {step['id']}"
        + (' --note "<your reply>"`' if rank.finishing(step) else f"`{_close_hint(conn, step)}")
        for step in own or handed
    )
    raise Conflict(
        f"{user_name()} handed a step on this item to an agent. The answer, and any decision that follows, goes on"
        f" that step, not on a new one. Answer on {named}"
    )


def refuse_second_card(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> None:
    """An agent's new ask on an item that already has an open card is refused (SPEC NEXT-55): two cards on one task
    read to the user as two conversations about the same work. The agent rewrites the open card to cover
    both, withdraws it, or puts a separate concern on its own item. A handed step is `refuse_answer_elsewhere`'s
    case, and a finish step that closes it (`last_handed_step`) goes through there. A permission ask, which
    Cockpit answers with Allow, is not a card about the work and neither counts nor is refused; nor is a connector
    sign-in (connector_signin.py), which Cockpit puts. A card whose close or
    withdraw waits for the user's timer (`HELD_CLOSE`) is gone once the user pauses, so it does not count either. Nor
    does a session's question step (questions.py): the next poll closes it once another card on its item speaks for
    its session, so the agent's answer to it takes its place."""
    if not actor.startswith("agent:") or fields.get("permission") is not None or not _asks_anew(conn, fields):
        return
    if last_handed_step(conn, fields, actor) is not None:
        return
    others = _cards(conn, fields["item_id"], fields["need"])
    if not others:
        return
    step = others[0]
    raise Conflict(
        f"Item {fields['item_id']} already has an open card for {user_name()}: step {step['id']} (need"
        f" {step['need']}, “{step['ask']}”). One task shows one card at a time. Rewrite that step to cover both with"
        f" a put on need {step['need']}, or withdraw it with `cockpit step withdraw {step['id']}` and put this one."
        " Only a separate concern, which the user can settle on its own, or a part split off a big task goes on its"
        " own item."
    )


def refuse_unexplained_rewrite(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> None:
    """An agent's put that rewrites the text of an open step whose card would then show the changed band (SPEC
    NEXT-61) needs its `changed` line, which the band shows, so the user learns what changed without rereading the
    card. The band shows when the user read the step LOOK_SECONDS or more since their last message or press on the
    item (`step_changes`); a timer still running on the step counts up to now, since a put held behind it lands once
    it stops. Checked where the put arrives, so a put held behind the user's timer and replayed later by
    `release_held` is checked once, and Cockpit's own rewrites need no line."""
    if not actor.startswith("agent:") or (fields.get("changed") or "").strip():
        return
    existing = db.row(conn.execute(
        "SELECT * FROM steps WHERE item_id = ? AND need = ? AND status = 'open' AND withdrawn_at IS NULL",
        (fields["item_id"], fields["need"]),
    ).fetchone())
    if existing is None or not any(
        name in fields and history.card_text(name, existing[name]) != history.card_text(name, fields[name])
        for name in STEP_TEXT_FIELDS
    ):
        return
    presses = ", ".join("?" for _ in _USER_PRESSES)
    acted_at = conn.execute(
        "SELECT MAX(at) FROM ("
        " SELECT created_at AS at FROM messages WHERE author = 'user' AND item_id = ?"
        " UNION ALL SELECT created_at FROM messages WHERE author = 'user'"
        " AND step_id IN (SELECT id FROM steps WHERE item_id = ?)"
        f" UNION ALL SELECT e.at FROM events e WHERE e.actor = 'user' AND e.item_id = ? AND e.kind IN ({presses}))",
        (fields["item_id"], fields["item_id"], fields["item_id"], *_USER_PRESSES),
    ).fetchone()[0] or ""
    now = db.now_iso()
    seconds = _read_time(conn, existing["id"], acted_at, now)[0]
    running = conn.execute(
        "SELECT started_at FROM time_spans WHERE step_id = ? AND ended_at IS NULL", (existing["id"],)
    ).fetchone()
    if running is not None:
        seconds += _seconds_between(max(running["started_at"], acted_at), now)
    if seconds < LOOK_SECONDS:
        return
    raise Invalid(
        f"{user_name()} read step {existing['id']} for {round(seconds)} s since their last message or press, so its"
        ' card will show "Changed after you read it". Add `changed`: one line, at most 100 characters, saying what'
        ' changed, such as "The tests finished; the result is now at the top."'
    )


def _cards(conn: sqlite3.Connection, item_id: int, need: str) -> list[dict[str, Any]]:
    """The item's open cards other than the step on `need`, oldest first: what `refuse_second_card` counts."""
    return db.rows(conn.execute(
        f"SELECT s.id, s.need, s.ask FROM steps s WHERE s.item_id = ? AND {OPEN} AND s.handoff_message_id IS NULL"
        f" AND s.permission = 'null' AND s.signin = 'null' AND s.need != ? AND s.need NOT GLOB 'question:*'"
        f" AND NOT {HELD_CLOSE}"
        " ORDER BY s.id",
        (item_id, need),
    ).fetchall())


def joined_item(conn: sqlite3.Connection, item_id: int) -> int:
    """The item a merged item's merges end at (SPEC NEXT-55); an item never merged is its own."""
    while (row := conn.execute("SELECT merged_into FROM items WHERE id = ?", (item_id,)).fetchone()) and row[0] is not None:
        item_id = row[0]
    return item_id


def refuse_on_merged_item(item: dict[str, Any], actor: str) -> None:
    """An agent's write to an item merged into another goes to that item instead (SPEC NEXT-55)."""
    if actor == "user" or not item.get("merged_into"):
        return
    raise Conflict(
        f"Item {item['id']} ({item['title']}) was merged into item {item['merged_into']}. Put this on item"
        f" {item['merged_into']} instead."
    )


SQLITE_MAX_INTEGER = 2**63 - 1

# What an item merge moves from the side item to the item it joins, by table: every row tied to the item. Events
# move only for the side item's steps, so the joined item's own life (created, edited, completed) stays its own.
MERGE_MOVES = (
    ("messages", ""), ("feedback", ""), ("item_images", ""), ("item_files", ""), ("item_pages", ""), ("writing_examples", ""),
    ("progress_marks", ""), ("side_chats", ""), ("page_comments", ""), ("events", " AND step_id IS NOT NULL"),
    ("closures", " AND kind = 'step'"),
)


def _item_by_ref(conn: sqlite3.Connection, ref: int | str) -> dict[str, Any]:
    """The item by id, or by key when `ref` is text that is not all ASCII digits. A number past SQLite's largest
    integer names no item."""
    if isinstance(ref, str) and ref.isascii() and ref.isdigit():
        # Compared as text: Python refuses to turn more than 4,300 digits into a number.
        digits, largest = ref.lstrip("0") or "0", str(SQLITE_MAX_INTEGER)
        if (len(digits), digits) > (len(largest), largest):
            raise NotFound(f"item {ref} does not exist")
        ref = int(digits)
    if isinstance(ref, int):
        return get_item(conn, ref)
    found = db.row(conn.execute("SELECT * FROM items WHERE key = ?", (ref,)).fetchone())
    if found is None:
        raise NotFound(f"no item with key {ref}")
    return found


def merge_item(conn: sqlite3.Connection, side_ref: int | str, main_ref: int | str, note: str, actor: str) -> dict[str, Any]:
    """Merge the side item into the main item (SPEC NEXT-55): its steps, messages, attachments and sessions move to
    the main item, its open cards are withdrawn, its handed steps stay with their agents on the main item, and the
    side item is archived with `merged_into`, as are the items merged into it before. The main item's next card then
    covers both. While the user's timer runs
    on a step of either item, the merge waits until the timer stops, so a card the user reads does not change under
    them; `held` says so."""
    with db.transaction(conn):
        side, main = _item_by_ref(conn, side_ref), _item_by_ref(conn, main_ref)
        if side["id"] == main["id"]:
            raise Invalid("an item cannot merge into itself")
        if main.get("merged_into"):
            raise Conflict(f"item {main['id']} was itself merged into item {main['merged_into']}; merge into that one")
        if side.get("merged_into"):
            raise Conflict(f"item {side['id']} was already merged into item {side['merged_into']}")
        if actor != "user" and (side["archived"] or side["stage"] == "done"):
            raise Conflict(
                f"Item {side['id']} ({side['title']}) is closed, so there is nothing open to merge. Mention it on item"
                f" {main['id']} instead if it helps."
            )
        refuse_on_closed_item(main, actor, "A merge would add open work to it.")
        on = running_step(conn)
        if on is not None and get_step(conn, on)["item_id"] in (side["id"], main["id"]):
            held = _hold(conn, on, "item_merge", actor, {"side": side["id"], "main": main["id"], "note": note})
            return {"merged": None, "held": held, "item": main}
        now = db.now_iso()
        handed = []
        # The side item's open cards as the user last saw them, for the merge's line on the joined card.
        cards = []
        for step in db.rows(conn.execute(f"SELECT * FROM steps s WHERE s.item_id = ? AND {OPEN} ORDER BY id", (side["id"],)).fetchall()):
            if step["permission"] is None:
                cards.append({"id": step["id"], "ask": step["ask"]})
            if step["handoff_message_id"] is not None:
                handed.append(step["id"])
            elif step["permission"] is None:
                # A snoozed side card closes too: the joined card covers its ask, and the band lists it.
                conn.execute("UPDATE steps SET snoozed_until = NULL WHERE id = ?", (step["id"],))
                step_action(conn, step["id"], "withdraw", {}, actor)
        moved = db.rows(conn.execute("SELECT * FROM steps WHERE item_id = ? ORDER BY id", (side["id"],)).fetchall())
        taken = {row[0] for row in conn.execute("SELECT need FROM steps WHERE item_id = ?", (main["id"],))}
        for step in moved:
            need = step["need"]
            # A handed step keeps its need, so its agent's put on it still lands; any other moved step is closed or
            # withdrawn and takes a need of its own, so it never holds a need the main item may want later.
            if step["id"] not in handed or need in taken:
                need = next(
                    candidate for candidate in (f"{step['need']}:from-{side['id']}", *(
                        f"{step['need']}:from-{side['id']}-{n}" for n in range(2, len(taken) + 3)
                    )) if candidate not in taken
                )
            taken.add(need)
            conn.execute(
                "UPDATE steps SET item_id = ?, need = ?, merged_from = ? WHERE id = ?", (main["id"], need, side["id"], step["id"])
            )
        for table, only in MERGE_MOVES:
            conn.execute(f"UPDATE {table} SET item_id = ? WHERE item_id = ?{only}", (main["id"], side["id"]))
        sessions = list(dict.fromkeys(main["sessions"] + side["sessions"]))
        urls = {link["url"] for link in main["links"]}
        links = main["links"] + [link for link in side["links"] if link["url"] not in urls]
        # The side task's picture moved with its images; it becomes the main task's when that has none.
        conn.execute(
            "UPDATE items SET sessions = ?, links = ?, updated_at = ?, updated_by = ?,"
            " cover_image_id = COALESCE(cover_image_id, (SELECT cover_image_id FROM items WHERE id = ?)) WHERE id = ?",
            (json.dumps(sessions), json.dumps(links), now, actor, side["id"], main["id"]),
        )
        conn.execute(
            "UPDATE items SET archived = 1, archived_at = ?, archived_by = ?, merged_into = ?, updated_at = ?,"
            " updated_by = ?, cover_image_id = NULL WHERE id = ?",
            (now, actor, main["id"], now, actor, side["id"]),
        )
        # Items merged into the side earlier now name the main item, so a refusal sends their writes to where the work is.
        conn.execute("UPDATE items SET merged_into = ? WHERE merged_into = ?", (main["id"], side["id"]))
        merge_id = conn.execute(
            "INSERT INTO item_merges (item_id, from_item_id, from_key, from_title, moved_steps, note, actor, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (main["id"], side["id"], side["key"], side["title"], json.dumps(cards), note, actor, now),
        ).lastrowid
        patterns.record(conn, "item.merged_into", actor, side["id"], None, None, {"into": main["id"], "note": note})
        patterns.record(conn, "item.merged_in", actor, main["id"], None, None, {"from": side["id"], "note": note})
        _drop_away(conn, side["id"])
        fill_queue(conn, datetime.now(UTC))
    open_steps = db.rows(conn.execute(
        f"SELECT s.id, s.need, s.ask, s.handoff_message_id FROM steps s WHERE s.item_id = ? AND {OPEN} ORDER BY id", (main["id"],)
    ).fetchall())
    return {
        "merged": {"id": merge_id, "from": side["id"], "into": main["id"], "steps": [step["id"] for step in moved]},
        "held": None,
        "item": get_item(conn, main["id"]),
        "open_steps": open_steps,
    }


def last_user_acts(conn: sqlite3.Connection, item_ids: list[int]) -> dict[int, str]:
    """When the user last wrote or pressed on each of these items: their latest message on the item or one of its
    steps, or their latest press answering one of its steps (`_USER_PRESSES`). Items they never acted on are left out."""
    marks = ", ".join("?" for _ in item_ids)
    presses = ", ".join("?" for _ in _USER_PRESSES)
    return dict(conn.execute(
        "SELECT item_id, MAX(at) FROM ("
        f" SELECT item_id, created_at AS at FROM messages WHERE author = 'user' AND item_id IN ({marks})"
        " UNION ALL SELECT s.item_id, g.created_at FROM messages g JOIN steps s ON s.id = g.step_id"
        f" WHERE g.author = 'user' AND s.item_id IN ({marks})"
        f" UNION ALL SELECT item_id, at FROM events WHERE actor = 'user' AND item_id IN ({marks}) AND kind IN ({presses})"
        ") GROUP BY item_id",
        (*item_ids, *item_ids, *item_ids, *_USER_PRESSES),
    ).fetchall())


def item_merges(
    conn: sqlite3.Connection, item_ids: list[int], acted: dict[int, str]
) -> dict[int, list[dict[str, Any]]]:
    """Each item's merges the user has not acted on since (SPEC NEXT-55): the page shows them as a banner on the
    item's card until the user's next message or press on the item. `acted` is `last_user_acts` for these items.
    Oldest first."""
    if not item_ids:
        return {}
    marks = ", ".join("?" for _ in item_ids)
    found: dict[int, list[dict[str, Any]]] = {}
    for merge in db.rows(conn.execute(
        f"SELECT m.* FROM item_merges m WHERE m.item_id IN ({marks}) ORDER BY m.at, m.id", item_ids,
    ).fetchall()):
        if acted.get(merge["item_id"], "") > merge["at"]:
            continue
        found.setdefault(merge["item_id"], []).append(
            {key: merge[key] for key in ("id", "from_item_id", "from_key", "from_title", "moved_steps", "note", "actor", "at")}
        )
    return found


# The user's timer time on a card that counts as reading it (SPEC NEXT-61): less is a glance. A rewrite of a card the
# user only glanced at since their last act on the task shows no band, and once they read the rewritten card this long
# and stop, its band goes.
LOOK_SECONDS = 30

# The user's presses on a step that answer it, as the changed band and the merge band count them.
_USER_PRESSES = ("step.ran", "step.allowed", "step.done", "step.dismiss")


def _seconds_between(start: str, end: str) -> float:
    return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())


def _read_time(conn: sqlite3.Connection, step_id: int, start: str, end: str) -> tuple[float, str | None]:
    """The user's timer time on the step between `start` and `end`, counting only stopped timers, and when the last
    of those stopped (None when none ran)."""
    seconds = 0.0
    last = None
    for span in conn.execute(
        "SELECT started_at, ended_at FROM time_spans WHERE step_id = ? AND ended_at IS NOT NULL"
        " AND ended_at > ? AND started_at < ?",
        (step_id, start, end),
    ):
        stop = min(span["ended_at"], end)
        seconds += _seconds_between(max(span["started_at"], start), stop)
        last = max(last or stop, stop)
    return seconds, last


def step_changes(
    conn: sqlite3.Connection, item_ids: list[int], acted: dict[int, str]
) -> dict[int, list[dict[str, Any]]]:
    """Each item's agent rewrites of its open steps that the user read before (SPEC NEXT-61), which the user has not
    read, nor acted on, since: the page shows them as a band on the step's card until the user's next message or
    press on the item, as for a merge (`item_merges`), or until the user's timer ran LOOK_SECONDS on the rewritten
    card. A rewrite counts what the user read only since their last message or press on the item before it; under
    LOOK_SECONDS is a glance and shows no band. Each change has `read_seconds`, that reading time, and `read_until`,
    when it stopped. `acted` is `last_user_acts` for these items. Oldest first."""
    if not item_ids:
        return {}
    marks = ", ".join("?" for _ in item_ids)
    found: dict[int, list[dict[str, Any]]] = {}
    now = db.now_iso()
    for change in db.rows(conn.execute(
        "SELECT c.*, s.item_id FROM step_changes c JOIN steps s ON s.id = c.step_id"
        f" WHERE s.item_id IN ({marks}) AND s.status = 'open' AND s.withdrawn_at IS NULL ORDER BY c.at, c.id",
        item_ids,
    ).fetchall()):
        # A change the user acted on since is gone; otherwise their last act on the item came before it.
        acted_at = acted.get(change["item_id"], "")
        if acted_at > change["at"]:
            continue
        read_seconds, read_until = _read_time(conn, change["step_id"], acted_at, change["at"])
        if read_seconds < LOOK_SECONDS or _read_time(conn, change["step_id"], change["at"], now)[0] >= LOOK_SECONDS:
            continue
        found.setdefault(change["item_id"], []).append(
            {key: change[key] for key in ("id", "step_id", "note", "actor", "at")}
            | {"read_seconds": round(read_seconds), "read_until": read_until}
        )
    return found


def upsert_step(conn: sqlite3.Connection, fields: dict[str, Any], actor: str) -> dict[str, Any]:
    """Create or update the step for (item, need). A closed step stays closed.

    Returns the step and, when nothing changed because the step was closed,
    `skipped` with the reason, so a sweep never reopens what the user finished or
    dismissed. A withdrawn step comes back as new: its fields start from
    STEP_DEFAULTS and its age from now. A new step waits as ready next and
    takes a place in the user's queue at once when one is free (`queued_at` says
    which), or by its score (`_stronger_first`). The text the user reads must fit
    TEXT_LIMITS. An agent's put on the step whose timer runs waits until the
    timer stops (`held` says so). An agent's put that changes the text of a step
    the user's timer ran on before records the change, with the put's `changed`
    note, for the page's changed band (`step_changes`). A put that gives the step a new time until which it is useful
    (`expires_at`) gives it a place at once (`_place_expiring`, SPEC NEXT-60).
    """
    now = db.now_iso()
    item_id = fields["item_id"]
    with db.transaction(conn):
        # Read in the put's transaction, so a completion or close that lands first is the one it sees.
        item = get_item(conn, item_id)  # raises NotFound for an unknown item
        refuse_on_merged_item(item, actor)
        existing = db.row(
            conn.execute("SELECT * FROM steps WHERE item_id = ? AND need = ?", (item_id, fields["need"])).fetchone()
        )
        if existing is None or existing["withdrawn_at"] is not None or existing["status"] != "open":
            # A new ask; a step still open on the item, such as one the user handed over, is still answered on.
            refuse_on_closed_item(item, actor, "A new step here would reach their queue on a finished task.")
        if existing is not None and existing["status"] != "open":
            return {
                "step": existing,
                "skipped": f"step {existing['id']} was {existing['status']} by {existing['updated_by']}; "
                "use a new need for a new ask",
                "held": None,
                "hint": None,
            }
        sent = {name: value for name, value in fields.items() if name not in ("item_id", "need", "changed")}
        stamp = {"updated_at": now, "updated_by": actor}
        changed = {
            name for name, value in sent.items()
            if existing is None or history.card_text(name, existing[name]) != history.card_text(name, value)
        }
        # Rewriting a handed step's ask replaces its earlier question: drop stale buttons and reply_hint unless
        # the rewrite supplies new ones (SPEC NEXT-37). Leave move and action steps' answers intact.
        if (
            existing is not None
            and existing["withdrawn_at"] is None
            and existing["handoff_message_id"] is not None
            and "ask" in changed
            and not MOVE_NEED.match(fields["need"])
            and not ACTION_NEED.match(fields["need"])
        ):
            if "answers" not in sent:
                sent["answers"] = []
                if existing["answers"]:
                    changed.add("answers")
            if "reply_hint" not in sent:
                sent["reply_hint"] = ""
                if existing["reply_hint"]:
                    changed.add("reply_hint")
        if existing is None or existing["withdrawn_at"] is not None or changed - {"score", "reasons"}:
            # The sweeper's ranking of a step, also when it repeats the step's text, leaves who prepared it as it was.
            stamp |= {"prepared_at": now, "prepared_by": actor}
        if STEP_TEXT_FIELDS & sent.keys():
            # The skill has agents check live state just before they write a step's text.
            stamp |= {"checked_at": now, "checked_by": actor, "check_note": ""}
        if (existing is None or existing["withdrawn_at"] is not None) and not fields.get("ask"):
            raise Invalid("a new step needs an ask")
        _check_step_text(sent, fields["need"], actor)
        kept_step = existing if existing is not None and existing["withdrawn_at"] is None else None
        expires_at = sent["expires_at"] if "expires_at" in sent else kept_step["expires_at"] if kept_step else None
        timed = expires_at is not None and (kept_step is None or kept_step["expires_at"] != expires_at)
        if timed and rank.parse_time(expires_at) <= rank.parse_time(now):  # ty: ignore[unsupported-operator]
            raise Invalid(
                f"expires_at {expires_at} has passed already (it is {now}). Give the step a time still"
                " ahead, or leave expires_at out when the step stays useful."
            )
        # Checked when the put gives the time or names the session, so a later put cannot take the session away.
        if expires_at is not None and (timed or "session_id" in sent):
            session_id = sent["session_id"] if "session_id" in sent else kept_step and kept_step["session_id"]
            if not session_id and not item["sessions"]:
                raise Invalid(
                    "A step with expires_at needs a session to tell when the time passes: set the step's session_id"
                    " or link a session to its item."
                )
        if sent.get("closes"):
            _check_closes(conn, item_id, sent["closes"], actor)
        if "core_links" in sent:
            _check_core_links(sent["core_links"])
        if "closes" in sent or "answers" in sent:
            kept = existing if existing is not None and existing["withdrawn_at"] is None else {}
            closes = sent["closes"] if "closes" in sent else kept.get("closes")
            answers = (sent["answers"] if "answers" in sent else kept.get("answers")) or []
            if closes and any(answer["closes"] for answer in answers):
                raise Invalid(
                    "A step with a list of tasks to close has one close key, the list's own (SPEC CONTROL-23): on a"
                    " finish step it completes this task too. Offer its answers without closes."
                )
        if ACTION_NEED.match(fields["need"]) and (existing is None or existing["withdrawn_at"] or "answers" in sent):
            answers = sent.get("answers") or []
            if not any(not answer["closes"] for answer in answers):
                raise Invalid(
                    f"A {fields['need']!r} step offers its action as an answer that does not close, such as"
                    ' "Merge it". Its ask says what the session does on that press.'
                )
        if MOVE_NEED.match(fields["need"]) and "answers" in sent and actor != "cockpit":
            raise Invalid(
                f"Cockpit sets the answers of a move step ({fields['need']!r}): the page carries each one out itself,"
                " and a plain answer would message the stopped session. Leave answers out of the put."
            )
        if MERGE_NEED.match(fields["need"]) and any(answer["closes"] for answer in sent.get("answers") or []):
            raise Invalid(
                f"A {fields['need']!r} step stays with its session after the merge. The session follows the change"
                ' through the configured release stages. Offer "I merged it on GitHub" without closes, so the press hands the'
                " step to the session."
            )
        for answer in sent.get("answers") or []:
            if not answer["closes"] and DONE_ANSWER.match(answer["text"]):
                raise Invalid(
                    f"The answer {answer['text']!r} keeps the task open, yet it starts like Task done, the key beside"
                    " it that completes the task (SPEC NEXT-59). When this answer leaves no work on the task, give it"
                    " closes: true, and Task done makes way for it. When work continues, start with what the user did"
                    ' or what the session does next, such as "I added it; carry on".'
                )
        _check_figures(conn, item_id, [sent.get("body") or "", *(detail["body"] for detail in sent.get("details") or [])])
        if existing is not None and actor != "user" and _waits(conn, existing["id"]):
            held = _hold(conn, existing["id"], "step_put", actor, fields)
            return {"step": existing, "skipped": None, "held": held, "hint": None}
        if existing is None:
            values = _encode(sent, STEP_JSON) | stamp | {"item_id": item_id, "need": fields["need"], "created_at": now}
            columns = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            step_id = conn.execute(f"INSERT INTO steps ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid
            event = "created"
        else:
            step_id = existing["id"]
            values = _encode(sent, STEP_JSON) | stamp
            event = "updated"
            # The user's Allow stays final while the step asks for the same rule; another rule, or the step put back
            # after a withdrawal, is a new ask (NEXT-41).
            if "permission" in sent and sent["permission"] != existing["permission"]:
                values["permission_allowed_at"] = None
            # A new time, or none, starts over: the session hears once about each time that passes.
            if "expires_at" in changed:
                values["expiry_told_at"] = None
            if existing["withdrawn_at"]:
                values = _encode(STEP_DEFAULTS | sent, STEP_JSON) | stamp | {
                    "withdrawn_at": None, "created_at": now, "permission_allowed_at": None, "expiry_told_at": None,
                }
                event = "created"
            assignments = ", ".join(f"{name} = ?" for name in values)
            conn.execute(f"UPDATE steps SET {assignments} WHERE id = ?", (*values.values(), step_id))
            # A rewrite of a card the user looked at before; a rewrite waits while they look (`_waits`).
            if (
                event == "updated" and actor != "user" and changed & STEP_TEXT_FIELDS
                and conn.execute("SELECT 1 FROM time_spans WHERE step_id = ?", (step_id,)).fetchone()
            ):
                conn.execute(
                    "INSERT INTO step_changes (step_id, note, actor, at) VALUES (?, ?, ?, ?)",
                    (step_id, fields.get("changed") or "", actor, now),
                )
        # A new progress estimate is kept with its time, to check against the user's time (SPEC NEXT-35).
        before = None if existing is None or existing["withdrawn_at"] else existing["progress"]
        if sent.get("progress") is not None and sent["progress"] != before:
            conn.execute(
                "INSERT INTO progress_marks (step_id, item_id, at, progress, of_user_time) VALUES (?, ?, ?, ?, 1)",
                (step_id, item_id, now, sent["progress"]),
            )
        history.record_version(conn, step_id, actor, now)  # ty: ignore[invalid-argument-type]
        patterns.record_step(conn, event, actor, get_step(conn, step_id))  # ty: ignore[invalid-argument-type]
        now_moment = datetime.now(UTC)
        if event == "created" or "needs_mic" in changed:
            _hold_for_mic(conn, step_id, now_moment)  # ty: ignore[invalid-argument-type]
        fill_queue(conn, now_moment)
        _swap_places(conn, now_moment)
        if timed:
            _place_expiring(conn, step_id, now_moment)  # ty: ignore[invalid-argument-type]
        step = get_step(conn, step_id)  # ty: ignore[invalid-argument-type]
    return {"step": step, "skipped": None, "held": None, "hint": _finish_hint(conn, step, actor)}


def _finish_hint(conn: sqlite3.Connection, step: dict[str, Any], actor: str) -> str | None:
    """What an agent hears after putting a finish step whose body shows no picture and links no page: how to place
    a screenshot of the finished work (SPEC CONTROL-25). The put stands either way."""
    body = step["body"]
    if not actor.startswith("agent:") or not rank.finishing(step) or step_figures(body) or re.search(r"\]\(page:\d+\)", body):
        return None
    item_id = step["item_id"]
    images = [str(image["id"]) for image in conn.execute("SELECT id FROM item_images WHERE item_id = ? ORDER BY id", (item_id,))]
    have = (
        f"Item {item_id} has {'image' if len(images) == 1 else 'images'} {', '.join(images)}."
        if images
        else f"Add one with `cockpit image add {item_id} --file PATH --as NAME`."
    )
    return (
        f"this finish step's body shows no screenshot. When the work is something {user_name()} can see, place one"
        f" after the opening sentence as `![what it shows](image:ID)` and put the step again. {have}"
    )


def _visible_text(markdown: str) -> str:
    return BARE_URL.sub("", MARKDOWN_LINK.sub(r"\1", markdown)).replace("**", "").replace("`", "")


def body_words(body: str, need: str) -> int:
    """The words of `body` the user reads on a step with `need`, as BODY_WORDS counts them."""
    shown = QUOTE_MARK.sub("", body) if not need.startswith("reply:") else QUOTED_LINE.sub("", body)
    return len(_visible_text(shown).split())


ATTRIBUTION_PROBLEM = (
    "{name} opens with the line saying an agent posted it on {user}'s behalf; that line belongs only in draft, the"
    " text {user} posts under their own name. Start card text with its content"
)


def _opens_with_attribution(visible: str) -> bool:
    first = next((line for line in visible.splitlines() if line.strip()), "")
    return bool(ATTRIBUTION_LINE.search(first))


def _check_step_text(sent: dict[str, Any], need: str, actor: str) -> None:
    problems = []
    whole_body = actor == "cockpit" and need == WHOLE_BODY_NEED
    # Cockpit sends an answer as the user's message and a command inside its own.
    for text in [*(answer["text"] for answer in sent.get("answers") or []), (sent.get("command") or {}).get("run", "")]:
        if FORGED_HEADER.search(text):
            problems.append("an answer or command may not contain a line like Cockpit's sender header")
    for name, limit in TEXT_LIMITS.items():
        # The reply hint shows as plain text, a placeholder, so every character of it counts.
        raw = sent.get(name) or ""
        text = raw if name == "reply_hint" else _visible_text(QUOTED_LINE.sub("", raw))
        if len(text) > limit and not (whole_body and name == "body"):
            problems.append(f"{name} is {len(text)} characters; the limit is {limit}")
        if match := HEX_ID.search(text):
            problems.append(f"{name} contains {match.group()}; put commit hashes and session ids in details")
        if name != "reply_hint" and _opens_with_attribution(text):
            problems.append(ATTRIBUTION_PROBLEM.format(name=name, user=user_name()))
    if (words := body_words(sent.get("body") or "", need)) > BODY_WORDS and not whole_body:
        problems.append(
            f"body is {words} words; the limit is {BODY_WORDS}: keep the result, the answers to the user's questions"
            " and what the press does, and move the rest to details"
        )
    if len(sent.get("details") or []) > DETAILS_LIMIT:
        problems.append(
            f"details has {len(sent['details'])} sections; the limit is {DETAILS_LIMIT}: merge them or leave the least needed out"
        )
    for detail in sent.get("details") or []:
        text = _visible_text(QUOTED_LINE.sub("", detail["body"]))
        if _opens_with_attribution(text):
            problems.append(ATTRIBUTION_PROBLEM.format(name=f"details section {detail['title']!r}", user=user_name()))
        if len(text) > DETAIL_CHARS:
            problems.append(
                f"details section {detail['title']!r} is {len(text)} characters; the limit is {DETAIL_CHARS}: "
                "keep what the reader may check and link the rest"
            )
    if problems:
        raise Invalid("; ".join(problems))


def _check_figures(conn: sqlite3.Connection, item_id: int, texts: list[str]) -> None:
    """Each figure a step shows is a shared page or an image on the step's own item (SPEC NEXT-17)."""
    problems = []
    for kind, number in sorted(set().union(*(step_figures(text) for text in texts))):
        table = "item_pages" if kind == "page" else "item_images"
        found = conn.execute(f"SELECT item_id FROM {table} WHERE id = ?", (number,)).fetchone()
        if found is None or found["item_id"] != item_id:
            problems.append(f"{kind}:{number} is not a {kind} on item {item_id}; add it with `cockpit {kind} add {item_id}`")
    if problems:
        raise Invalid("; ".join(problems))


def _ranked_open(
    conn: sqlite3.Connection, items: dict[int, dict[str, Any]], now: datetime
) -> dict[str, list[dict[str, Any]]]:
    """Open steps of the given (unarchived) items: the user's queue, ready next and snoozed, each in rank order,
    and the steps the user handed to agents, in the order the user handed them."""
    # `items` was read just before: a step whose item another request created in between joins on the next read.
    open_steps = [
        step for step in db.rows(
            conn.execute(f"SELECT s.* FROM steps s JOIN items i ON i.id = s.item_id WHERE {OPEN} AND i.archived = 0").fetchall()
        )
        if step["item_id"] in items
    ]
    ordered = rank.order([step for step in open_steps if step["handoff_message_id"] is None], items, now)
    handed = rank.order([step for step in open_steps if step["handoff_message_id"] is not None], items, now)
    return {
        "queue": [step for step in ordered["queue"] if step["queued_at"]],
        "ready_next": [step for step in ordered["queue"] if not step["queued_at"]],
        "snoozed": ordered["snoozed"],
        "with_agents": sorted(handed["queue"] + handed["snoozed"], key=lambda step: step["handoff_message_id"]),
    }


def _items_with_open_steps(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    # Only the items with an open step: the ranking reads no other, and reading all of them is most of the time.
    # Items a part keeps off the main page stay out of the queue and its places.
    hidden = parts.hidden_items(conn)
    return {
        item["id"]: item for item in db.rows(conn.execute(
            f"SELECT * FROM items WHERE archived = 0 AND id IN (SELECT s.item_id FROM steps s WHERE {OPEN})"
        ).fetchall())
        if item["id"] not in hidden
    }


def listed_steps(conn: sqlite3.Connection, now: datetime, opened: set[int]) -> dict[str, list[int]]:
    """The ids of the open steps in each list the page shows (the user's queue, ready next, snoozed and the steps
    handed to agents), in the page's order, without the rest of the state: a page back from the background checks
    the cards it shows against them (SPEC UI-60). `opened` as for `page_state`."""
    items = _items_with_open_steps(conn)
    if opened:
        items |= {item_id: item for item_id, item in _unarchived_items(conn).items() if item_id in opened}
    ordered = _ranked_open(conn, items, now)
    return {group: [step["id"] for step in steps] for group, steps in ordered.items()}


def at_dialogs(sessions: list[Session]) -> list[Session]:
    """The Claude sessions at a dialog in their terminal, which Blocked and waiting lists (SPEC PERM-8); the sweep's
    own session stays off it."""
    return [
        session for session in sessions
        if session.provider == "claude" and session.waits_on_dialog and session.name not in SWEEP_SESSION_NAMES
    ]


def queue(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """The user's queue, in the order the page shows it."""
    return _ranked_open(conn, _items_with_open_steps(conn), now)["queue"]


def queue_top(conn: sqlite3.Connection, now: datetime, count: int) -> list[dict[str, Any]]:
    """The first `count` steps of the user's queue, in the order the page shows them."""
    return queue(conn, now)[:count]


def sweep_board(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    """The user's queue, ready next, handed and snoozed steps, each step in a few fields, and the counts and
    warnings a sweep checks first: what `cockpit sweep board` shows, without the page's state."""
    items = _items_with_open_steps(conn)
    ordered = _ranked_open(conn, items, now)
    on_it = running_step(conn)

    def brief(step: dict[str, Any]) -> dict[str, Any]:
        item = items[step["item_id"]]
        return {
            "id": step["id"], "item_id": step["item_id"], "key": item["key"], "title": item["title"],
            "need": step["need"], "score": step["score"], "ask": step["ask"], "early": bool(step["early"]),
            "needs_mic": bool(step["needs_mic"]), "snooze_reason": step["snooze_reason"],
            "expires_at": step["expires_at"], "snoozed_until": step["snoozed_until"], "user_on_it": step["id"] == on_it,
        }

    handoffs = {
        message["id"]: message for message in db.rows(conn.execute(
            "SELECT id, session_id, new_cwd, state, created_at FROM messages WHERE id IN"
            f" ({','.join('?' * len(ordered['with_agents']))})",
            [step["handoff_message_id"] for step in ordered["with_agents"]],
        ).fetchall())
    }
    stale = _iso(now - timedelta(minutes=30))
    sweep = db.kv_get(conn, "last_sweep")
    running = sweep_running(conn, now) is not None
    warnings = newer_database_warnings(conn) + unlinked_warnings(conn)
    if sweep is not None and not sweep["finished_at"] and not running:
        warnings += stopped_sweep_warnings(conn, sweep, now)
    return {
        "local_now": now.astimezone(config.setup().timezone).strftime("%A %Y-%m-%d %H:%M ") + config.setup().timezone.key,
        "last_sweep": sweep,
        "sweep_running": running,
        "warnings": warnings,
        "unread_feedback": conn.execute("SELECT COUNT(*) FROM feedback WHERE read_at IS NULL").fetchone()[0],
        "page_errors": conn.execute("SELECT COUNT(*) FROM page_errors WHERE taken_at IS NULL").fetchone()[0],
        "failed_messages": conn.execute(
            "SELECT COUNT(*) FROM messages WHERE state = 'failed' AND dismissed_at IS NULL"
        ).fetchone()[0],
        "stale_messages": conn.execute(
            "SELECT COUNT(*) FROM messages WHERE state = 'queued' AND created_at < ?", (stale,)
        ).fetchone()[0],
        "queue": [brief(step) for step in ordered["queue"]],
        "ready_next": [brief(step) for step in ordered["ready_next"]],
        "snoozed": [brief(step) for step in ordered["snoozed"]],
        "with_agents": [
            brief(step) | {"handoff": handoffs[step["handoff_message_id"]]} for step in ordered["with_agents"]
        ],
    }


def check_step(conn: sqlite3.Connection, step_id: int, note: str, actor: str) -> dict[str, Any]:
    """Record that an agent checked an open step against live state and found it still valid."""
    with db.transaction(conn):
        step = get_step(conn, step_id)
        if step["status"] != "open" or step["withdrawn_at"]:
            raise Conflict(f"step {step_id} is {'withdrawn' if step['withdrawn_at'] else step['status']}")
        conn.execute(
            "UPDATE steps SET checked_at = ?, checked_by = ?, check_note = ? WHERE id = ?",
            (db.now_iso(), actor, note, step_id),
        )
        step = get_step(conn, step_id)
        patterns.record_step(conn, "checked", actor, step)
    return step


# Time on a step (SPEC TRACK-2): the user starts a step's timer with its play button, one timer
# runs at a time, and the timer stops when the user pauses it or the step leaves the user. The step
# whose timer runs is the step the user is on (SPEC NEXT-16).


def running_step(conn: sqlite3.Connection) -> int | None:
    """The step whose timer runs, which is the step the user is on; None while no timer runs."""
    record = conn.execute("SELECT step_id FROM time_spans WHERE ended_at IS NULL").fetchone()
    return record["step_id"] if record else None


def hold_step(conn: sqlite3.Connection, step_id: int) -> dict[str, Any]:
    """The user opened, pressed or started answering a queued step on the page (SPEC NEXT-16): it keeps its place
    while the user is on it, as a step whose timer ran there does (`_started_in_place`), and the step they were on
    before gives way to a stronger waiting step (`_swap_places`). A step with no place is left as it is; `held` says
    whether this one has a place to keep."""
    moment = datetime.now(UTC)
    with db.transaction(conn):
        # A press that arrives after the step's snooze holds nothing: the snooze let the place go.
        if _snoozed(get_step(conn, step_id), moment):
            return {"held": False}
        held = conn.execute(
            "UPDATE steps SET held_at = ? WHERE id = ? AND queued_at IS NOT NULL AND status = 'open'"
            " AND withdrawn_at IS NULL AND handoff_message_id IS NULL",
            (moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", step_id),
        ).rowcount
        if held:
            _swap_places(conn, moment)
    return {"held": held == 1}


def _hold(conn: sqlite3.Connection, step_id: int, kind: str, actor: str, data: dict[str, Any]) -> str:
    """Keep an agent's write to a step it waits on (`_waits`) until its release, inside the caller's transaction;
    returns what the agent is told."""
    conn.execute(
        "INSERT INTO held_changes (step_id, kind, actor, data, created_at) VALUES (?, ?, ?, ?, ?)",
        (step_id, kind, actor, json.dumps(data), db.now_iso()),
    )
    if running_step(conn) != step_id:
        return f"An earlier change to step {step_id} waits to apply. This change applies right after it."
    return (
        f"{user_name()}'s timer runs on step {step_id}. This change waits until {user_name()} pauses the timer or"
        f" the step leaves them. Until then `cockpit get` marks the step {user_name().upper()} IS ON IT."
    )


def _waits(conn: sqlite3.Connection, step_id: int) -> bool:
    """An agent's write to this step waits (`_hold`): the user's timer runs on it, or an earlier write to it still
    waits for its release, which a write applied now would overtake."""
    return conn.execute(
        "SELECT 1 FROM time_spans WHERE step_id = ? AND ended_at IS NULL UNION ALL SELECT 1 FROM held_changes WHERE step_id = ?",
        (step_id, step_id),
    ).fetchone() is not None


def release_held(conn: sqlite3.Connection) -> int:
    """Apply, oldest first, the agents' changes that waited for a step's timer to stop; returns how many
    applied. One the step no longer takes (the user closed it meanwhile) is logged and dropped; any other error
    leaves the step's changes held and propagates."""
    steps = [
        row[0] for row in conn.execute(
            "SELECT step_id FROM held_changes h WHERE NOT EXISTS"
            " (SELECT 1 FROM time_spans t WHERE t.step_id = h.step_id AND t.ended_at IS NULL) GROUP BY step_id ORDER BY MIN(id)"
        )
    ]
    applied = 0
    for step_id in steps:
        # A step's changes are read, deleted and applied in one transaction, so they apply in the order they were
        # made: when the wake loop and the user's pause release at the same moment, the one that deletes the rows
        # applies them; a timer started on the step since the first read keeps them all held; an agent's write that
        # arrives after the pause and before this release waits behind them (`_waits`), and none of them waits for
        # another while they apply, since the step has no held row left. An error that propagates leaves them all held.
        with db.transaction(conn):
            if conn.execute("SELECT 1 FROM time_spans WHERE step_id = ? AND ended_at IS NULL", (step_id,)).fetchone():
                continue
            changes = db.rows(conn.execute("SELECT * FROM held_changes WHERE step_id = ? ORDER BY id", (step_id,)).fetchall())
            conn.execute("DELETE FROM held_changes WHERE step_id = ?", (step_id,))
            applied += sum(_apply_held(conn, change) for change in changes)
    return applied


def _apply_held(conn: sqlite3.Connection, change: dict[str, Any]) -> bool:
    """Apply one held change inside the release's transaction; False when the step no longer takes it."""
    data = change["data"]
    try:
        if change["kind"] == "step_put":
            upsert_step(conn, data, change["actor"])
        elif change["kind"] == "item_merge":
            merge_item(conn, data["side"], data["main"], data["note"], change["actor"])
        elif change["kind"] == "step_action":
            step_action(conn, change["step_id"], data["action"], data["body"], change["actor"])
        else:
            upsert_item(conn, data, change["actor"])
    except (Conflict, Invalid, NotFound, Forbidden) as error:
        if change["kind"] == "item_put":
            # A held item close without a finish step would go unreported
            # (SPEC CONTROL-19), so it is an error to see, not a step that moved on.
            log.error("%s's close of item %s, held on step %s since %s, is dropped: %s",
                      change["actor"], data.get("key"), change["step_id"], change["created_at"], error)
            return False
        if change["kind"] == "item_merge":
            # The agent heard that the merge waits and wrote no joined card of its own, so a dropped merge leaves
            # two tasks the agent takes for one: an error to see.
            log.error("%s's merge of item %s into item %s, held on step %s since %s, is dropped: %s",
                      change["actor"], data["side"], data["main"], change["step_id"], change["created_at"], error)
            return False
        log.info("%s's %s on step %s, held while %s was on it, no longer applies: %s",
                 change["actor"], change["kind"], change["step_id"], user_name(), error)
        return False
    return True


TIMER_PAGE_PRESS = re.compile(r"t-([0-9a-f]{32})-([1-9][0-9]{0,8})-([1-9][0-9]{0,18})")


def _timer_page_press(press: str | None, step_id: int) -> tuple[str, int] | None:
    found = TIMER_PAGE_PRESS.fullmatch(press or "")
    if found is None or found[3] != str(step_id):
        return None
    return found[1], int(found[2])


def _remember_timer_press(conn: sqlite3.Connection, page_press: tuple[str, int]) -> bool:
    page, sequence = page_press
    now = datetime.now(UTC)
    conn.execute("DELETE FROM timer_page_presses WHERE at < ?", (_iso(now - timedelta(days=1)),))
    return bool(conn.execute(
        "INSERT INTO timer_page_presses (page, sequence, at) VALUES (?, ?, ?)"
        " ON CONFLICT (page) DO UPDATE SET sequence = excluded.sequence, at = excluded.at"
        " WHERE excluded.sequence > timer_page_presses.sequence",
        (page, sequence, _iso(now)),
    ).rowcount)


def start_timer(conn: sqlite3.Connection, step_id: int, press: str | None) -> dict[str, Any]:
    """Start the timer on an open step the user holds; one running on another step stops (`switch`),
    and what agents did to that step meanwhile applies. `press`: the page's id for the press, kept on the span
    (`pause_timer_at`); None for a page that sends no press id. The page sends a start as an action named by its
    press (actions.py), so a repeat after a lost answer gets the first answer and does nothing. A repeat the
    action record let through (the first try failed after its span began, applying held changes) finds the span
    by its press and does nothing either.

    Returns {"started": False} when the step's timer already runs, the press began a span before, or a newer
    start or a pause from the same page took its place.
    """
    with db.transaction(conn):
        step = get_step(conn, step_id)
        page_press = _timer_page_press(press, step_id)
        superseded = page_press is not None and not _remember_timer_press(conn, page_press)
        reason = _untimeable(conn, step)
        if reason is None:
            if superseded or running_step(conn) == step_id:
                return {"started": False}
            if press is not None and conn.execute("SELECT 1 FROM time_spans WHERE start_press = ?", (press,)).fetchone():
                return {"started": False}
            now = db.now_iso()
            conn.execute("UPDATE time_spans SET ended_at = ?, ended_by = 'switch' WHERE ended_at IS NULL", (now,))
            conn.execute(
                "INSERT INTO time_spans (step_id, started_at, start_press) VALUES (?, ?, ?)", (step_id, now, press)
            )
            # A start anywhere answers the question after a stop for no activity, as Return would (`_away`). It counts
            # as the user's input, so a stop a page worked out before it, for the span it ended, is refused (`stop_away`).
            db.kv_set(conn, "away", None)
            count = _count_input(conn)
            patterns.mark_seen(conn, step["item_id"], now, False)
    if reason is not None:
        raise Conflict(reason)
    release_held(conn)
    return {"started": True, "input_count": count}


def _untimeable(conn: sqlite3.Connection, step: dict[str, Any]) -> str | None:
    """Why the user cannot run a timer on the step, or None when they can."""
    if step["status"] != "open" or step["withdrawn_at"]:
        return f"step {step['id']} is {'withdrawn' if step['withdrawn_at'] else step['status']}"
    if step["handoff_message_id"] is not None:
        return f"step {step['id']} is with an agent"
    if _snoozed(step, datetime.now(UTC)):
        return f"step {step['id']} is snoozed"
    if get_item(conn, step["item_id"])["archived"]:
        return f"step {step['id']}'s item {step['item_id']} is closed"
    return None


def pause_timer(conn: sqlite3.Connection, step_id: int) -> dict[str, Any]:
    """The user pauses the step's running timer; it stays paused until the user presses play. What agents did to
    the step meanwhile applies now."""
    with db.transaction(conn):
        get_step(conn, step_id)
        if not _stop_timer(conn, step_id, "pause", db.now_iso()):
            raise Conflict(f"no timer runs on step {step_id}")
    release_held(conn)
    return {"paused": True}


def pause_timer_at(
    conn: sqlite3.Connection, step_id: int, pressed: datetime, start_press: str | None
) -> dict[str, Any]:
    """The user paused the step's timer at `pressed`, however late the pause arrives; otherwise as `pause_timer`.

    The span that ran on the step at the press ends at the press: a timer started since, on another page, runs on,
    and one a done, a hand-off, a switch or another page's pause ended after the press ends at the press instead.
    Times are kept to the second: when one span ended and the next started in the press's second (another page
    paused and started the timer again then), the earlier one is the one that ran, and the later one runs on.
    `start_press`: the id of the page's start of the step that came just before this pause, or None. The span that
    start began at or after the press (both pressed while the page had no connection) ends where it started, also
    when the start's answer never came back. If the named start has not arrived yet, the pause cancels it without
    creating a span. A repeat after a lost answer is the page's action, which Cockpit answers once (actions.py).
    """
    with db.transaction(conn):
        get_step(conn, step_id)
        at = _iso(min(pressed, datetime.now(UTC)))
        page_press = _timer_page_press(start_press, step_id)
        if page_press is not None:
            _remember_timer_press(conn, page_press)
        span = conn.execute(
            "SELECT id, ended_at, started_at AS stop FROM time_spans WHERE step_id = ? AND start_press = ?"
            " AND started_at >= ?",
            (step_id, start_press, at),
        ).fetchone()
        if span is None:
            span = conn.execute(
                "SELECT id, ended_at, start_press, ? AS stop FROM time_spans WHERE step_id = ? AND started_at <= ?"
                " AND (ended_at IS NULL OR ended_at >= ?) ORDER BY started_at, id LIMIT 1",
                (at, step_id, at, at),
            ).fetchone()
            if span is not None and page_press is not None:
                found = _timer_page_press(span["start_press"], step_id)
                if found is not None and found[0] == page_press[0] and found[1] > page_press[1]:
                    span = None
        if span is None:
            if page_press is not None:
                return {"paused": False}
            raise Conflict(f"no timer ran on step {step_id} when the pause was pressed")
        if span["ended_at"] is None or span["ended_at"] > span["stop"]:
            conn.execute("UPDATE time_spans SET ended_at = ?, ended_by = 'pause' WHERE id = ?", (span["stop"], span["id"]))
    if span["ended_at"] is None:
        release_held(conn)
    return {"paused": True}


def note_input(conn: sqlite3.Connection, at: str) -> int:
    """The user's input reached Cockpit at `at` (kv `user_input`), counted (`_count_input`). One transaction, so a stop
    never sees the time without the count. Returns the count."""
    with db.transaction(conn):
        db.kv_set(conn, "user_input", at)
        return _count_input(conn)


def note_seen(conn: sqlite3.Connection, now: datetime) -> int | None:
    """A page with the running timer was on screen at `now` (SPEC TRACK-5; kv `timer_on_screen`), at most once a minute:
    activity for the timer on every device, counted (`_count_input`) so a stop worked out before it does nothing. It
    is not input: sweeps (SPEC SWEEP-11) and the time sheet go by input only, so a page left open keeps neither going.
    Returns the count it made; None when it noted nothing."""
    with db.transaction(conn):
        noted = db.kv_get(conn, "timer_on_screen")
        if noted is not None and now - datetime.fromisoformat(noted) < timedelta(minutes=1):
            return None
        db.kv_set(conn, "timer_on_screen", _iso(now))
        return _count_input(conn)


def stop_forgotten_timer(conn: sqlite3.Connection, now: datetime) -> None:
    """Activity reached Cockpit at `now` (a page's input or its running timer on screen) while a timer ran after more
    than an hour without any (SPEC TRACK-5): the page should have stopped it at the last activity and did not, so
    Cockpit stops it then, as the page's stop does (`stop_away`). The page then runs the timer on from the next
    input, as for any return after more than an hour, with Return's toast and Undo. Logs a warning: the usual cause is a
    device asleep or a tab the browser froze, where no page script runs, so this stop is the designed backstop.
    Call it before the report notes its activity."""
    with db.transaction(conn):
        span = conn.execute("SELECT id, step_id, started_at FROM time_spans WHERE ended_at IS NULL").fetchone()
        if span is None:
            return
        activity = _input(conn)["last"]
        last = max(span["started_at"], activity) if activity else span["started_at"]
        if now - rank.parse_time(last) <= timedelta(seconds=AWAY_RETURN_LIMIT):  # ty: ignore[unsupported-operator]
            return
        conn.execute("UPDATE time_spans SET ended_at = ?, ended_by = 'away' WHERE id = ?", (last, span["id"]))
        if _untimeable(conn, get_step(conn, span["step_id"])) is None:
            db.kv_set(conn, "away", {"id": uuid.uuid4().hex, "span_id": span["id"], "step_id": span["step_id"], "since": last})
        log.warning("step %s's timer ran without activity from %s until %s and no page stopped it; it now ends at %s",
                    span["step_id"], last, _iso(now), last)
    release_held(conn)


def _count_input(conn: sqlite3.Connection) -> int:
    """kv `input_count` counts the user's inputs that reached Cockpit (`note_input`, and each timer start), so a page's
    stop of the timer can tell input came after the state it went by, even within one second (`stop_away`). Returns
    the new count, which the page that sent the input goes by too: its own input is not news to it."""
    count = _input_count(conn) + 1
    db.kv_set(conn, "input_count", count)
    return count


def _input_count(conn: sqlite3.Connection) -> int:
    return db.kv_get(conn, "input_count") or 0


def _input(conn: sqlite3.Connection) -> dict[str, Any]:
    """When a Cockpit page last reported the user's input (`/api/presence`, at most once a minute; SPEC SWEEP-11) or
    the running timer's page on screen (`note_seen`), whichever came later (None before either), and the count of
    both up to it. The page counts it as activity beside its own when it asks whether the user left the running timer
    (SPEC TRACK-5), so input or a page on screen on another device keeps the timer going. One statement reads them
    all, so they belong together: a page that went by a newer count with an older time would stop the timer despite
    the activity between them."""
    stored = {
        row["key"]: json.loads(row["value"])
        for row in conn.execute("SELECT key, value FROM kv WHERE key IN ('user_input', 'timer_on_screen', 'input_count')")
    }
    times = [time for time in (stored.get("user_input"), stored.get("timer_on_screen")) if time]
    return {"last": max(times) if times else None, "count": stored.get("input_count") or 0}


def stop_away(conn: sqlite3.Connection, step_id: int, since: str, seen: int) -> dict[str, Any]:
    """The page saw no activity from `since` on while the step's timer ran (SPEC TRACK-5): the span that ran at
    `since` ends then, as if the user had paused it then; also when a close, a hand-off or another step's timer
    ended it later. When the timer ran until now, every page asks whether the time away counts
    (`_away`), and `away` names that question. `seen` is the count of the user's inputs the page knew of
    (the state's `input.count`): {"stopped": False} when input reached Cockpit since, from another device, a start or an answer to
    the question, such as Add, that a delayed stop from another page would undo. When another page's stop of the same
    stretch came first, its question is this stop's too."""
    with db.transaction(conn):
        step = get_step(conn, step_id)
        if _input_count(conn) != seen:
            return {"stopped": False, "away": None}
        # A page whose clock runs ahead of the server's names a time still to come: the timer stops now.
        since = min(since, db.now_iso())
        asked = _away(conn)
        if asked is not None and asked["step_id"] == step_id:
            stopped = conn.execute("SELECT started_at FROM time_spans WHERE id = ?", (db.kv_get(conn, "away")["span_id"],)).fetchone()
            if stopped is not None and stopped["started_at"] <= since:
                return {"stopped": True, "away": asked["id"]}
        span = conn.execute(
            "SELECT id, ended_at FROM time_spans WHERE step_id = ? AND started_at <= ?"
            " AND (ended_at IS NULL OR ended_at >= ?) ORDER BY started_at DESC, id DESC LIMIT 1",
            (step_id, since, since),
        ).fetchone()
        if span is None:
            raise Conflict(f"step {step_id}'s timer did not run at {since}")
        conn.execute("UPDATE time_spans SET ended_at = ?, ended_by = 'away' WHERE id = ?", (since, span["id"]))
        question = None
        if span["ended_at"] is None and _untimeable(conn, step) is None:
            question = uuid.uuid4().hex
            db.kv_set(conn, "away", {"id": question, "span_id": span["id"], "step_id": step_id, "since": since})
    release_held(conn)
    return {"stopped": True, "away": question}


def _away(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The question every page asks after a timer stopped for no activity (SPEC TRACK-5), while it waits for the
    user's answer (kv `away`, which `stop_away` sets): its `id`, the step and when its timer stopped. A start
    anywhere answers it, as Return would; the step leaving the user (`_stop_timer`), its item's close or a correction
    of its item's time drops it (`_drop_away`). None also while the step cannot be timed or is gone."""
    away = db.kv_get(conn, "away")
    if away is None:
        return None
    record = conn.execute("SELECT * FROM steps WHERE id = ?", (away["step_id"],)).fetchone()
    step = db.rows([record])[0] if record else None
    if step is None or _untimeable(conn, step) is not None:
        return None
    now = datetime.now(UTC).replace(microsecond=0)
    item = get_item(conn, step["item_id"])
    return {
        "id": away["id"],
        "step_id": step["id"],
        "item_id": item["id"],
        "item_title": item["title"],
        "since": away["since"],
        "seconds": sum(length for _, length in _item_spans(conn, item["id"], now)),
    }


def _running_timer(conn: sqlite3.Connection, timers: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    """The running timer for the header, from `_timers`: its step and item, and the item's time before this span."""
    running = next(((step_id, timer) for step_id, timer in timers.items() if timer["started_at"]), None)
    if running is None:
        return None
    step_id, timer = running
    return {
        "step_id": step_id,
        "item_id": timer["item_id"],
        "item_title": get_item(conn, timer["item_id"])["title"],
        "started_at": timer["started_at"],
        "seconds": sum(each["seconds"] for each in timers.values() if each["item_id"] == timer["item_id"]),
    }


def timer_check(conn: sqlite3.Connection) -> dict[str, Any]:
    """The state's `timer`, `input` and `away` alone, in a fraction of the state's time: a page back after a stretch
    without activity asks about it at once, rather than after the whole state came (SPEC TRACK-5)."""
    return {"timer": _running_timer(conn, _timers(conn)), "input": _input(conn), "away": _away(conn)}


def _drop_away(conn: sqlite3.Connection, item_id: int) -> None:
    """A correction of the item's time, or its close, settles the question about its step's time without activity."""
    away = db.kv_get(conn, "away")
    if away is None:
        return
    step = conn.execute("SELECT item_id FROM steps WHERE id = ?", (away["step_id"],)).fetchone()
    if step is None or step["item_id"] == item_id:
        db.kv_set(conn, "away", None)


def answer_away(conn: sqlite3.Connection, step_id: int, question: str, add: bool) -> dict[str, Any]:
    """The user's answer to the question (`_away`, by its id) after the step's timer stopped for no activity (SPEC
    TRACK-5). Return (`add` false) starts the timer from now; Add runs the stopped span on, so the time without
    activity counts once. Cockpit takes the first answer: {"answered": False} when that question is no longer open
    (answered on another page, a timer started, the step left the user, or a later question). Return keeps the
    question's stretch (kv `away_returned`), so its Undo can count it after all (`undo_away_return`), and says how
    long it left out (`left_out`, in seconds)."""
    with db.transaction(conn):
        away = _away(conn)
        if away is None or (away["step_id"], away["id"]) != (step_id, question):
            return {"answered": False}
        answer: dict[str, Any] = {"answered": True}
        if not add:
            start_timer(conn, step_id, None)
            # The stretch ends where the timer runs on, so Undo counts no second twice.
            until = conn.execute("SELECT started_at FROM time_spans WHERE ended_at IS NULL").fetchone()["started_at"]
            db.kv_set(conn, "away_returned", {"id": question, "step_id": step_id, "since": away["since"], "until": until})
            answer["left_out"] = (rank.parse_time(until) - rank.parse_time(away["since"])).total_seconds()  # ty: ignore[unsupported-operator]
        else:
            if datetime.now(UTC) - rank.parse_time(away["since"]) > timedelta(seconds=ADD_LIMIT):  # ty: ignore[unsupported-operator]
                raise Invalid(f"adds at most {ADD_LIMIT // 3600} hours at once")
            span_id = db.kv_get(conn, "away")["span_id"]
            conn.execute("UPDATE time_spans SET ended_at = NULL, ended_by = NULL WHERE id = ?", (span_id,))
            db.kv_set(conn, "away", None)
        # The answer is the user's input, which a stop from before it must not undo (`stop_away`).
        answer["input_count"] = note_input(conn, db.now_iso())
    return answer


def undo_away_return(conn: sqlite3.Connection, step_id: int, question: str) -> dict[str, Any]:
    """The user undoes Return on the question (`answer_away`, by its id): the stretch without activity counts after
    all, as Add would have counted it, as a span of the step from the timer's stop to the Return. Once per Return:
    {"undone": False} when that question's Return was undone already, or a later Return took its place."""
    with db.transaction(conn):
        returned = db.kv_get(conn, "away_returned")
        if returned is None or (returned["step_id"], returned["id"]) != (step_id, question):
            return {"undone": False}
        get_step(conn, step_id)
        since, until = returned["since"], returned["until"]
        if rank.parse_time(until) - rank.parse_time(since) > timedelta(seconds=ADD_LIMIT):  # ty: ignore[unsupported-operator]
            raise Invalid(f"adds at most {ADD_LIMIT // 3600} hours at once")
        # A span the user added, as setting the item's time higher adds one (SPEC TRACK-7).
        conn.execute(
            "INSERT INTO time_spans (step_id, started_at, ended_at, ended_by) VALUES (?, ?, ?, 'corrected')",
            (step_id, since, until),
        )
        db.kv_set(conn, "away_returned", None)
    return {"undone": True}


def _item_spans(conn: sqlite3.Connection, item_id: int, now: datetime) -> list[tuple[sqlite3.Row, int]]:
    """The item's timer spans, newest first, each with its length in seconds (a running one up to `now`)."""
    get_item(conn, item_id)
    spans = conn.execute(
        "SELECT t.id, t.step_id, t.started_at, t.ended_at FROM time_spans t JOIN steps s ON s.id = t.step_id"
        " WHERE s.item_id = ? ORDER BY t.started_at DESC, t.id DESC",
        (item_id,),
    ).fetchall()
    return [
        (span, round(((rank.parse_time(span["ended_at"]) or now) - rank.parse_time(span["started_at"])).total_seconds()))  # ty: ignore[unsupported-operator]
        for span in spans
    ]


def _add_span(conn: sqlite3.Connection, item_id: int, spans: list[tuple[sqlite3.Row, int]], seconds: int, now: datetime) -> None:
    """Add `seconds` the timers missed on the item (SPEC TRACK-7): work before its newest span started, so a
    running timer runs on as it was. The span goes at the latest time before then that no timer span and no
    feedback the user wrote covers, so the timesheet, which counts overlapping time once, counts all of it."""
    if seconds > ADD_LIMIT:
        raise Invalid(f"adds at most {ADD_LIMIT // 3600} hours at once")
    if not spans:
        raise Invalid(f"item {item_id} has no timed step to add time to: start a step's timer first")
    newest = spans[0][0]
    end: datetime = rank.parse_time(newest["started_at"])  # ty: ignore[invalid-assignment]
    while True:
        start = end - timedelta(seconds=seconds)
        # Taken time: each span with a length (a play and a pause in one second leave an empty one), and each
        # feedback's writing time, which ends when it was sent (timesheet.py).
        (clash,) = conn.execute(
            """SELECT MIN(started) FROM (
                   SELECT started_at AS started, COALESCE(ended_at, :now) AS ended FROM time_spans
                   WHERE ended_at IS NULL OR ended_at > started_at
                   UNION ALL
                   SELECT strftime('%Y-%m-%dT%H:%M:%SZ', created_at, printf('-%d seconds', seconds)), created_at
                   FROM feedback WHERE seconds > 0
               ) WHERE started < :end AND ended > :start""",
            {"now": _iso(now), "end": _iso(end), "start": _iso(start)},
        ).fetchone()
        if clash is None:
            break
        end = rank.parse_time(clash)  # ty: ignore[invalid-assignment]
    conn.execute(
        "INSERT INTO time_spans (step_id, started_at, ended_at, ended_by) VALUES (?, ?, ?, 'corrected')",
        (newest["step_id"], _iso(start), _iso(end)),
    )


def add_item_time(conn: sqlite3.Connection, item_id: int, seconds: int) -> dict[str, Any]:
    """The user adds `seconds` to the time their steps' timers counted on the item (SPEC TRACK-7)."""
    with db.transaction(conn):
        now = datetime.now(UTC).replace(microsecond=0)
        _add_span(conn, item_id, _item_spans(conn, item_id, now), seconds, now)
        _drop_away(conn, item_id)
    return {"added": seconds}


def set_item_time(conn: sqlite3.Connection, item_id: int, seconds: int) -> dict[str, Any]:
    """The user sets the time their steps' timers counted on the item to `seconds`. Lower: the newest time goes
    first, and a running timer keeps running from now. Higher: the difference is added as in `add_item_time`."""
    with db.transaction(conn):
        now = datetime.now(UTC).replace(microsecond=0)
        _drop_away(conn, item_id)
        lengths = _item_spans(conn, item_id, now)
        total = sum(length for _, length in lengths)
        if seconds > total:
            _add_span(conn, item_id, lengths, seconds - total, now)
            return {"seconds": seconds}
        cut = total - seconds
        for span, length in lengths:
            if cut <= 0:
                break
            take = min(cut, length)
            cut -= take
            if take == length:
                conn.execute("DELETE FROM time_spans WHERE id = ?", (span["id"],))
            elif span["ended_at"] is None:
                conn.execute(
                    "UPDATE time_spans SET ended_at = ?, ended_by = 'corrected' WHERE id = ?",
                    (_iso(now - timedelta(seconds=take)), span["id"]),
                )
            else:
                conn.execute(
                    "UPDATE time_spans SET ended_at = ? WHERE id = ?",
                    (_iso(rank.parse_time(span["ended_at"]) - timedelta(seconds=take)), span["id"]),  # ty: ignore[unsupported-operator]
                )
            if span["ended_at"] is None:
                conn.execute("INSERT INTO time_spans (step_id, started_at) VALUES (?, ?)", (span["step_id"], _iso(now)))
    return {"seconds": seconds}


def _stop_timer(conn: sqlite3.Connection, step_id: int, reason: str, now: str) -> int:
    """End the step's running span with `reason`, inside the caller's transaction; 1 if one ran. The step leaves
    the user (a close, a snooze, a hand-off) or the user paused it: a question about its time without activity
    goes too (`_away`)."""
    away = db.kv_get(conn, "away")
    if away is not None and away["step_id"] == step_id:
        db.kv_set(conn, "away", None)
    return conn.execute(
        "UPDATE time_spans SET ended_at = ?, ended_by = ? WHERE step_id = ? AND ended_at IS NULL", (now, reason, step_id)
    ).rowcount


def _timers(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """Per step with any tracked time: the item, the seconds of its ended spans, and when its
    running span started (None when none runs)."""
    return {
        record["step_id"]: {
            "item_id": record["item_id"],
            "seconds": record["seconds"],
            "started_at": record["started_at"],
        }
        for record in conn.execute(
            "SELECT t.step_id, s.item_id,"
            " SUM(CASE WHEN t.ended_at IS NULL THEN 0"
            " ELSE strftime('%s', t.ended_at) - strftime('%s', t.started_at) END) AS seconds,"
            " MAX(CASE WHEN t.ended_at IS NULL THEN t.started_at END) AS started_at"
            " FROM time_spans t JOIN steps s ON s.id = t.step_id GROUP BY t.step_id"
        ).fetchall()
    }


# A wake this soon after a snooze is its Undo, which records the same event as a later Unsnooze; the page offers Undo
# for eight seconds.
SNOOZE_UNDO_SECONDS = 60
NO_EFFORT: dict[str, Any] = {
    "snoozes": 0, "last_snoozed_at": None, "user_minutes": 0, "progress": None, "minutes_since_progress": 0,
}


def _item_efforts(conn: sqlite3.Connection, item_ids: set[int], now: datetime) -> dict[int, dict[str, Any]]:
    """Per item of `item_ids`, what the sweeper weighs for work the user puts off or sinks time into (SPEC RANK-22):
    how often the user snoozed its steps, leaving out a snooze they took back with Undo, and when last; the user's
    tracked minutes on it, a running timer counted to `now`; its latest estimate of the user's time spent; and the
    user's minutes since that estimate last rose, or all their minutes when it never rose. The estimates of the earlier
    kind (how far the work was, `of_user_time` 0) measure something else and are left out."""
    efforts: dict[int, dict[str, Any]] = {}
    ids = json.dumps(sorted(item_ids))

    def effort(item_id: int) -> dict[str, Any]:
        return efforts.setdefault(item_id, dict(NO_EFFORT))

    # The times of each item's snoozes that stand, per step. A wake takes back only the snooze just before it.
    # The item-first index reads only these items' snoozes; for the order the planner would pick events_kind_at.
    standing: dict[int, dict[int, list[datetime]]] = {}
    asleep: set[int] = set()
    for event in conn.execute(
        "SELECT item_id, step_id, at, json_extract(data, '$.aside') AS aside"
        " FROM events INDEXED BY events_item_actor_kind_at"
        " WHERE kind = 'step.snooze' AND actor = 'user' AND step_id IS NOT NULL"
        " AND item_id IN (SELECT value FROM json_each(?)) ORDER BY at, id",
        (ids,),
    ).fetchall():
        times = standing.setdefault(event["item_id"], {}).setdefault(event["step_id"], [])
        at = rank.parse_time(event["at"])
        if event["aside"]:
            times.append(at)
            asleep.add(event["step_id"])
            continue
        if event["step_id"] in asleep and (at - times[-1]).total_seconds() <= SNOOZE_UNDO_SECONDS:
            times.pop()
        asleep.discard(event["step_id"])
    for item_id, steps in standing.items():
        times = [at for each in steps.values() for at in each]
        if times:
            effort(item_id).update(snoozes=len(times), last_snoozed_at=_iso(max(times)))

    rose_at: dict[int, datetime] = {}
    for mark in conn.execute(
        "SELECT item_id, at, progress FROM progress_marks WHERE of_user_time = 1"
        " AND item_id IN (SELECT value FROM json_each(?)) ORDER BY at, id",
        (ids,),
    ).fetchall():
        item = effort(mark["item_id"])
        if item["progress"] is not None and mark["progress"] > item["progress"]:
            rose_at[mark["item_id"]] = rank.parse_time(mark["at"])
        item["progress"] = mark["progress"]

    seconds: dict[int, float] = {}
    stalled: dict[int, float] = {}
    for span in conn.execute(
        "SELECT s.item_id, t.started_at, t.ended_at FROM time_spans t JOIN steps s ON s.id = t.step_id"
        " WHERE s.item_id IN (SELECT value FROM json_each(?))",
        (ids,),
    ).fetchall():
        item_id = span["item_id"]
        started = rank.parse_time(span["started_at"])
        ended = rank.parse_time(span["ended_at"]) or now
        rose = rose_at.get(item_id)
        seconds[item_id] = seconds.get(item_id, 0) + max(0, (ended - started).total_seconds())
        stalled[item_id] = stalled.get(item_id, 0) + max(0, (ended - max(started, rose or started)).total_seconds())
    for item_id, total in seconds.items():
        item = effort(item_id)
        item["user_minutes"] = round(total / 60)
        item["minutes_since_progress"] = round(stalled[item_id] / 60)
    return efforts


def _unarchived_items(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    return {item["id"]: item for item in db.rows(conn.execute("SELECT * FROM items WHERE archived = 0").fetchall())}


def _page_items(
    conn: sqlite3.Connection, hidden: set[int], opened: set[int], now: datetime
) -> dict[int, dict[str, Any]]:
    """The unarchived items a page build reads: those on All work (`on_all_work`), those with an open step, those a
    part hides (whose sessions stay off the page with them) and those opened by their id."""
    kept = sorted(hidden | opened)
    return {item["id"]: item for item in db.rows(conn.execute(
        "SELECT * FROM items WHERE archived = 0 AND (stage IS NOT 'done'"
        " OR COALESCE(NULLIF(done_at, ''), updated_at) >= ? OR COALESCE(pinned_at, '') != ''"
        f" OR id IN (SELECT s.item_id FROM steps s WHERE {OPEN}) OR id IN ({', '.join('?' * len(kept))}))",
        (_iso(now - timedelta(days=DONE_RECENT_DAYS)), *kept),
    ).fetchall())}


def _ordinary_first(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ready-next steps in the order they take free places: an early look only after every other step (SPEC NEXT-42),
    so it shows while the user has room that no other step wants."""
    return sorted(steps, key=lambda step: bool(step["early"]))


def fill_queue(conn: sqlite3.Connection, now: datetime) -> None:
    """Give each free place in the user's queue to the ready-next step with the highest score, early looks last
    (`_ordinary_first`); call inside the write's transaction. Then each other step still waiting takes the place of
    a movable early look (`_movable`), weakest first, whatever their scores (SPEC NEXT-42): the user's queue filled
    up again, so the early look waits until there is room. This runs on every fill, so a take, an Undo or a restored
    item cannot leave an early look in a place another step waits for."""
    _fill_below(conn, now, None)


def _fill_below(conn: sqlite3.Connection, now: datetime, top: dict[str, Any] | None) -> None:
    """`fill_queue` with only the steps that would rank below `top` (`_below`)."""
    ranked = _ranked_open(conn, _items_with_open_steps(conn), now)
    free = max(0, QUEUE_LIMIT - len(ranked["queue"]))
    waiting = [step for step in _ordinary_first(ranked["ready_next"]) if _below(step, top, now)]
    # An ordinary place ends an earlier take, whose time may be a second ahead (`step_action` "take").
    for step in waiting[:free]:
        conn.execute("UPDATE steps SET queued_at = ?, taken_at = NULL WHERE id = ?", (_iso(now), step["id"]))
    ordinary = [step for step in waiting[free:] if not step["early"]]
    if ordinary:
        held = _kept_in_place(conn)
        early = [step for step in ranked["queue"] if step["early"] and _movable(step, held, now)
                 and (top is None or step["id"] != top["id"])]
        early.sort(key=lambda step: step["score"])
        _swap(conn, list(zip(ordinary, early)), now)


def _started_in_place(conn: sqlite3.Connection) -> set[int]:
    """The queued steps whose timer ran while they held their place, running now or paused since (also one started
    in ready next that took a place while it ran), and those the user opened or answered in there (`hold_step`):
    each keeps that place (SPEC NEXT-16) when another step would take it by score (`_stronger_first`) or by a take
    (`_take_place`, while other steps can make room). A take's place time can run seconds ahead of the clock
    (`_take_place`), so a taken step's place starts at its last take event instead (Take, or Take back: a return by
    the user). Times are to the second. A span that a hand-off ended (the user's message, Run or Allow: `hand_off`)
    in the second a place started belongs to the place the hand-off took the step out of, not to the one its quick
    return gave it; Undo's old place started before it and keeps it. A hand-off, snooze or withdraw clears a hold,
    so one at the second of the place time is the user's on this place.

    Only the step the user is on now keeps its place this way (`_user_on`): one opened yesterday and left there
    would keep a weaker step above stronger ones, so the list would show an order the next press undoes (SPEC NEXT-16)."""
    on = _user_on(conn)
    return {
        row[0] for row in conn.execute(
            "WITH placed AS (SELECT s.id, CASE WHEN s.taken_at IS s.queued_at THEN COALESCE((SELECT MAX(e.at)"
            " FROM events e WHERE e.step_id = s.id AND (e.kind = 'step.take' OR (e.kind = 'step.return'"
            " AND e.actor = 'user'))), s.queued_at) ELSE s.queued_at END AS at"
            f" FROM steps s WHERE s.queued_at IS NOT NULL AND {OPEN})"
            " SELECT DISTINCT t.step_id FROM time_spans t JOIN placed p ON p.id = t.step_id"
            " WHERE t.ended_at IS NULL OR julianday(t.ended_at) > julianday(p.at) OR (julianday(t.ended_at) ="
            " julianday(p.at) AND t.ended_by NOT IN ('hand_off', 'ran', 'allowed'))"
            " UNION SELECT p.id FROM placed p JOIN steps s ON s.id = p.id WHERE julianday(s.held_at) >= julianday(p.at)"
        )
        if row[0] in on
    }


def _user_on(conn: sqlite3.Connection) -> set[int]:
    """The steps the user is on now: the one whose timer runs, and the one their latest touch was on (opened,
    pressed, answered in, timed, closed or handed off). A touch on a step that has since left the queue leaves no
    queued step held, so the user's close lets the steps they opened before it go. Holds are to the millisecond, so
    of two in one second the later wins; other times are to the second, and in a tie a hold wins over a press, and a press over a timer's stop, the order the page sends them in (the page holds the
    step that follows a close, and pauses a timer as the user moves to another step)."""
    touches = [
        conn.execute(query).fetchone() for query in (
            "SELECT id, held_at FROM steps WHERE held_at IS NOT NULL ORDER BY held_at DESC, id DESC LIMIT 1",
            "SELECT step_id, at FROM events WHERE actor = 'user' AND step_id IS NOT NULL ORDER BY at DESC, id DESC LIMIT 1",
            "SELECT step_id, COALESCE(ended_at, started_at) AS at FROM time_spans ORDER BY at DESC, id DESC LIMIT 1",
        )
    ]
    latest = max((touch for touch in touches if touch), key=lambda touch: rank.parse_time(touch[1]), default=None)
    return {step for step in (running_step(conn), latest[0] if latest else None) if step is not None}


def _kept_in_place(conn: sqlite3.Connection) -> set[int]:
    """The steps that keep their places when another step would take them: the one the user is on
    (`_started_in_place`) and those holding the user's unsent words (`_with_draft`, SPEC NEXT-54)."""
    return _started_in_place(conn) | _with_draft(conn)


def _with_draft(conn: sqlite3.Connection) -> set[int]:
    """The steps whose reply box holds words the user has not sent, as the page keeps them on Cockpit (drafts.py) and
    its `hasDraft` reads them. A value other than a string, which a page before the draft check could store, holds no
    words."""
    return {
        int(key.removeprefix("drafts/msg:step:"))
        for key, value in conn.execute("SELECT key, value FROM drafts WHERE key LIKE 'drafts/msg:step:%' AND value != ''")
        if isinstance(words := json.loads(value), str) and words.strip()
    }


def _in_queue(step: dict[str, Any], now: datetime) -> bool:
    """Whether the step shows in the user's queue: it has a place, is not asleep and is not with an agent. A
    snoozed step keeps its place time while it sleeps, so `queued_at` alone does not say."""
    return step["queued_at"] is not None and not _snoozed(step, now) and step["handoff_message_id"] is None


def _resort_after_close(conn: sqlite3.Connection, now: datetime, took_place: bool) -> None:
    """`fill_queue` after the user's press took steps away (Done, Dismiss, Snooze, a hand-off, Task done, Close
    item, an archive); then, when one of them showed in the queue (`took_place`, from `_in_queue` before the
    press), each waiting step scored above a movable queued step takes its place (SPEC RANK-19). Such a press
    lets in only steps that rank below the queue's new top, so the step the list showed second leads (SPEC
    NEXT-16): a waiting step that would lead joins at the next put, return or sweep finish, or at the next fill when
    a place stays free. The page draws the same move with the press (`refilled` and `resorted` in app.js)."""
    if not took_place:
        fill_queue(conn, now)
        return
    queue = _ranked_open(conn, _items_with_open_steps(conn), now)["queue"]
    top = queue[0] if queue else None
    _fill_below(conn, now, top)
    _stronger_first(conn, now, top)


def _below(step: dict[str, Any], top: dict[str, Any] | None, now: datetime) -> bool:
    """Whether the waiting step, given a place now, would rank below `top`, the queue's first step at the user's
    press; any step does when there is no such step (None)."""
    if top is None:
        return True
    return rank.ranked([top, step | {"queued_at": _iso(now), "taken_at": None}], now)[0] is top


def _swap_places(conn: sqlite3.Connection, now: datetime) -> None:
    """`_stronger_first` after a put or return, unless a sweep runs: it scores the steps one put at a time, so a swap
    then would weigh a new score against one not yet rescored. The sweep's finish swaps once
    (`finish_sweep`); a sweep that goes silent stops counting as running (`sweep_running`), and the next put swaps."""
    if sweep_running(conn, now) is None:
        _stronger_first(conn, now, None)


def _stronger_first(conn: sqlite3.Connection, now: datetime, top: dict[str, Any] | None) -> None:
    """A ready-next step scored above a queued step takes its place, whatever the gap, and the other step waits as
    ready next (SPEC RANK-16, RANK-18, RANK-19): the queue's places always hold the best-ranked steps, so the list
    at the left shows the order the user gets them in. Only movable steps (`_movable`) give up their places. The
    highest waiting step meets the lowest movable step first. Runs when a step is put or returned (`_swap_places`),
    when a sweep finishes (`finish_sweep`) and after the user's close (`_resort_after_close`); not on every fill, so
    the user's Undo (`_give_back_places`) leaves the queue as it was. Only steps that would rank below `top` join
    (`_below`, from `_resort_after_close`)."""
    ranked = _ranked_open(conn, _items_with_open_steps(conn), now)
    held = _kept_in_place(conn)
    movable = sorted((step for step in ranked["queue"] if _movable(step, held, now)), key=lambda step: step["score"])
    pairs = []
    # An early look takes only an early look's place, never another step's; another step takes an early look's
    # place whatever the scores, in `fill_queue` (SPEC NEXT-42).
    for early in (False, True):
        strong_steps = [step for step in ranked["ready_next"] if bool(step["early"]) is early and _below(step, top, now)]
        weak_steps = [step for step in movable if bool(step["early"]) is early]
        for strong, weak in zip(strong_steps, weak_steps):
            if strong["score"] <= weak["score"]:
                break
            pairs.append((strong, weak))
    _swap(conn, pairs, now)


def _movable(step: dict[str, Any], held: set[int], now: datetime) -> bool:
    """A queued step another step may take the place of: not one whose timer ran in its place or the user opened
    there or that holds unsent words (`held`, from `_kept_in_place`), not one the user took, and not one useful only
    until a time that still runs (SPEC NEXT-60). A snooze keeps a place only while it sleeps: once it woke, a
    stronger step takes the place like any other's (SPEC RANK-19)."""
    return step["id"] not in held and not rank.taken(step) and not rank.expiring(step, now)


def _swap(conn: sqlite3.Connection, pairs: list[tuple[dict[str, Any], dict[str, Any]]], now: datetime) -> None:
    """Each (strong, weak) pair: the strong step takes the weak step's place, and the weak step waits in ready next."""
    for strong, weak in pairs:
        conn.execute("UPDATE steps SET queued_at = NULL WHERE id = ?", (weak["id"],))
        conn.execute("UPDATE steps SET queued_at = ?, taken_at = NULL WHERE id = ?", (_iso(now), strong["id"]))


def _give_back_places(conn: sqlite3.Connection, back_ids: list[int], left: datetime, now: datetime) -> None:
    """Steps that come back to their places (a reopen, a snooze undone, or the steps of an undone finish) leave
    the queue as it was: steps that took a place at or after `left`, when they left the queue, return to ready
    next, newest place first, while the queue is over QUEUE_LIMIT. The steps coming back, the step the user
    is on and the steps the user took to the top (SPEC NEXT-36) keep their places."""
    queue = _ranked_open(conn, _items_with_open_steps(conn), now)["queue"]
    keep = {*back_ids, running_step(conn)}
    later = [
        step for step in queue
        if step["id"] not in keep
        and not rank.taken(step)
        and not rank.expiring(step, now)
        and rank.parse_time(step["queued_at"]) >= left  # ty: ignore[unsupported-operator]
    ]
    later.sort(key=lambda step: (step["queued_at"], step["id"]), reverse=True)  # times are to the second
    for step in later[: max(0, len(queue) - QUEUE_LIMIT)]:
        conn.execute("UPDATE steps SET queued_at = NULL WHERE id = ?", (step["id"],))


def _take_place(conn: sqlite3.Connection, step_id: int, now_moment: datetime) -> None:
    """Put a step at the top of the user's queue, as a take (SPEC NEXT-36). Times are to the second: a take in the
    same second as the last one is a second later, so it leads. While the queue is over QUEUE_LIMIT, its last steps
    other than this one and the one whose timer runs go back to ready next: first those the user is not on, then,
    when only those are left, the weakest one the user is on or left words in (`_kept_in_place`), and a step
    whose time runs (SPEC NEXT-60) only when no other is left, so the queue keeps its four places. A snoozed step
    keeps its snooze and holds the place for when it wakes, so it counts only once it shows."""
    last = rank.parse_time(conn.execute("SELECT MAX(taken_at) FROM steps").fetchone()[0])
    taken = _iso(max(now_moment, last + timedelta(seconds=1)) if last else now_moment)
    conn.execute("UPDATE steps SET queued_at = ?, taken_at = ? WHERE id = ?", (taken, taken, step_id))
    _make_room(conn, step_id, now_moment)


def _make_room(conn: sqlite3.Connection, step_id: int, now: datetime) -> None:
    """While the queue is over QUEUE_LIMIT, send its last steps back to ready next, other than `step_id`, which just
    took a place, and the one the user is on (`_take_place` says which go first)."""
    queue = _ranked_open(conn, _items_with_open_steps(conn), now)["queue"]
    started = _kept_in_place(conn)
    others = [other for other in queue if other["id"] not in {step_id, running_step(conn)}]
    # The last steps go first, so the steps that stay longest stand first; within each kind the queue's order holds.
    others.sort(key=lambda other: 0 if rank.expiring(other, now) else 1 if other["id"] in started else 2)
    over = len(queue) - QUEUE_LIMIT
    for other in others[-over:] if over > 0 else []:
        conn.execute("UPDATE steps SET queued_at = NULL WHERE id = ?", (other["id"],))


def _place_expiring(conn: sqlite3.Connection, step_id: int, now: datetime) -> None:
    """Give a step that is useful only until a time a place in the user's queue now, where it leads while the time
    runs (`rank.order`, SPEC NEXT-60): a wait in ready next for a free place or a higher score could outlast the
    time. Another step makes room as for a take (`_make_room`). A step with an agent stays there."""
    step = get_step(conn, step_id)
    if step["queued_at"] is not None or step["handoff_message_id"] is not None:
        return
    conn.execute("UPDATE steps SET queued_at = ?, taken_at = NULL WHERE id = ?", (_iso(now), step_id))
    _make_room(conn, step_id, now)


def expired_step_text(step: dict[str, Any], item: dict[str, Any]) -> str:
    """What Cockpit tells a step's session when the time until which the step was useful passed with the step still
    open (SPEC NEXT-60)."""
    name = user_name()
    return (
        f"Step {step['id']} on item {item['id']} ({item['title']}), need {step['need']!r}, was useful until"
        f" {step['expires_at'][11:16]} UTC. That time has passed and {name} has not answered it. The card now tells"
        f" {name} that its time ran out.\n\n"
        "Make the step useful again or take it away. To renew it, do what gives it a new time, such as making a new"
        " link, and put the step again with the new text and a new `expires_at`; it then leads the queue again. When"
        " the step is still useful as it stands, put it with `expires_at` null. When it is no longer needed, withdraw"
        f" it. When a time on this step passed before, another short time is likely to pass the same way: prefer a"
        f" step without a time whose answer has you make the link the moment {name} presses it."
    )


def tell_expired(conn: sqlite3.Connection, checkouts_dir: Path, now: datetime) -> list[int]:
    """Message the session of each open step whose time (`expires_at`) passed, once for each time a step is given
    (SPEC NEXT-60), so the session renews the step instead of the user finding it of no use. A step the user handed
    to an agent has its answer and is left alone. A step counts as told (`expiry_told_at`) only together with its
    message, so one whose task has no session is told once the task has one. Returns the messages to deliver."""
    due = (
        f"FROM steps s JOIN items i ON i.id = s.item_id WHERE {OPEN} AND i.archived = 0"
        " AND s.handoff_message_id IS NULL AND s.expiry_told_at IS NULL AND julianday(s.expires_at) <= julianday(?)"
    )
    sent = []
    for (step_id,) in conn.execute(f"SELECT s.id {due}", (_iso(now),)).fetchall():
        # One step's failure, such as a locked database, leaves the other steps' messages to be delivered.
        try:
            with db.transaction(conn):
                # Asked again inside the transaction: the step may have been answered, renewed or told since the list.
                step = db.row(conn.execute(f"SELECT s.* {due} AND s.id = ?", (_iso(now), step_id)).fetchone())
                if step is None:
                    continue
                session_id = target_session(conn, step["item_id"], step_id)
                if session_id is None:
                    # The step stays untold: its card says only that the time ran out, and each later call looks
                    # for a session again.
                    log.error("step %s's time passed and neither it nor its item has a session to tell", step_id)
                    continue
                message = create_message(
                    conn, "cockpit", expired_step_text(step, get_item(conn, step["item_id"])),
                    {"item_id": step["item_id"], "session_id": session_id}, checkouts_dir,
                )
                conn.execute("UPDATE steps SET expiry_told_at = ? WHERE id = ?", (_iso(now), step_id))
        except Exception:
            log.exception("telling the session of step %s that its time passed failed", step_id)
            continue
        sent.append(message["id"])
    return sent


def _asked_by_user(item: dict[str, Any]) -> bool:
    """An open item the user added with Add (keys `todo-<id>`, which only Add makes), not one an agent marked a to-do."""
    return item["key"].startswith("todo-") and not item["archived"]


def _snoozed(step: dict[str, Any], now: datetime) -> bool:
    until = rank.parse_time(step["snoozed_until"])
    return until is not None and until > now


NO_MIC_KEY = "no_mic"
NO_MIC = "no mic"


def no_mic(conn: sqlite3.Connection, now: datetime) -> dict[str, Any] | None:
    """The No mic hold that runs now (SPEC VIEW-38), or None: `until`, `since`, and `before`, the user's own snoozes
    it replaced, by step id."""
    hold = db.kv_get(conn, NO_MIC_KEY)
    return hold if hold is not None and datetime.fromisoformat(hold["until"]) > now else None


def _sleep_for_mic(conn: sqlite3.Connection, step_id: int, until: str, actor: str, now: datetime) -> None:
    conn.execute(
        "UPDATE steps SET snoozed_until = ?, snooze_reason = ?, held_at = NULL WHERE id = ?", (until, NO_MIC, step_id)
    )
    _stop_timer(conn, step_id, "snooze", _iso(now))
    patterns.record_step(conn, "no_mic", actor, get_step(conn, step_id))


def _hold_for_mic(conn: sqlite3.Connection, step_id: int, now: datetime) -> None:
    """A step that just came to the user, or just got its mark, sleeps with the others while a No mic hold runs. As in
    `set_no_mic`, the user's own longer snooze stays, and a shorter one comes back when the hold ends first."""
    hold = no_mic(conn, now)
    step = get_step(conn, step_id)
    if hold is None or not step["needs_mic"] or step["handoff_message_id"] is not None:
        return
    before = {held_id: own for held_id, own in hold["before"].items() if held_id != str(step_id)}
    if _snoozed(step, now):
        own = step["snoozed_until"]
        if step["snooze_reason"] == NO_MIC or datetime.fromisoformat(own) >= datetime.fromisoformat(hold["until"]):
            return
        before[str(step_id)] = own
    db.kv_set(conn, NO_MIC_KEY, hold | {"before": before})
    _sleep_for_mic(conn, step_id, hold["until"], "cockpit", now)


def set_no_mic(
    conn: sqlite3.Connection, until: str | None, step_id: int | None, needs_mic: bool, now: datetime
) -> None:
    """The user has no microphone until `until` (SPEC VIEW-38): every open step that needs one sleeps until then, and
    so do those that come meanwhile (_hold_for_mic). None ends the hold and wakes them. `step_id` is a step whose
    mark changes to `needs_mic` first: the user pressed No mic on an unmarked step, or Undo takes that back. A step the
    user snoozed for longer keeps that snooze, and one snoozed for less has it back when the hold ends first."""
    if until is not None and datetime.fromisoformat(until) <= now:
        raise Invalid("No mic lasts until a time still to come")
    with db.transaction(conn):
        if step_id is not None:
            step = get_step(conn, step_id)
            if needs_mic and (step["status"] != "open" or step["handoff_message_id"] is not None):
                raise Conflict(f"step {step_id} is no longer waiting for the user")
            conn.execute("UPDATE steps SET needs_mic = ? WHERE id = ?", (needs_mic, step_id))
        hold = no_mic(conn, now)
        ranked = _ranked_open(conn, _items_with_open_steps(conn), now)
        took_place = False
        woken: list[int] = []
        before: dict[str, str] = {}
        for step in ranked["queue"] + ranked["ready_next"] + ranked["snoozed"]:
            held = hold is not None and step["snooze_reason"] == NO_MIC and _snoozed(step, now)
            target = until if step["needs_mic"] else None
            if not held and target is None:
                continue
            own = hold["before"].get(str(step["id"])) if hold and held else step["snoozed_until"]
            if own is not None and datetime.fromisoformat(own) <= now:
                own = None
            if target is not None and (own is None or datetime.fromisoformat(own) < datetime.fromisoformat(target)):
                if own is not None:
                    before[str(step["id"])] = own
                took_place = took_place or _in_queue(step, now)
                _sleep_for_mic(conn, step["id"], target, "user", now)
            elif held:
                conn.execute(
                    "UPDATE steps SET snoozed_until = ?, snooze_reason = NULL WHERE id = ?", (own, step["id"])
                )
                if own is None:
                    woken.append(step["id"])
                    patterns.record_step(conn, "no_mic_ended", "user", get_step(conn, step["id"]))
        since = hold["since"] if hold else _iso(now)
        db.kv_set(conn, NO_MIC_KEY, None if until is None else {"until": until, "since": since, "before": before})
        if woken:
            _give_back_places(conn, woken, datetime.fromisoformat(since), now)
        _resort_after_close(conn, now, took_place)
    release_held(conn)


def _set_aside_unsent(conn: sqlite3.Connection, message_id: int, now: str) -> bool:
    """The user took a step back before its hand-off message went out (it waited for Take back, SPEC MSG-8, or for
    the session's turn, SPEC MSG-3): the message is set aside unsent, as a dismissed failure (SPEC MSG-5).
    True when it was still waiting and is now set aside."""
    updated = conn.execute(
        "UPDATE messages SET state = 'failed', detail = ?, dismissed_at = ?, dismissed_by = 'user', dismiss_reason = ?,"
        " take_back_until = NULL WHERE id = ? AND state = 'queued'",
        (
            f"Not sent: {user_name()} took the step back first.",
            now,
            f"{user_name()} took the step back before it was sent",
            message_id,
        ),
    )
    if updated.rowcount:
        # Its page comments wait for the next answer again (SPEC NEXT-38).
        conn.execute(
            "UPDATE page_comments SET state = 'unsent', message_id = NULL, updated_at = ? WHERE message_id = ?",
            (now, message_id),
        )
        conn.execute("UPDATE page_choices SET message_id = NULL WHERE message_id = ?", (message_id,))
        message = get_message(conn, message_id)
        patterns.record(
            conn, "message.dismissed", "user", message["item_id"], message["step_id"], None,
            {"message_id": message_id, "reason": message["dismiss_reason"]},
        )
    return bool(updated.rowcount)


def step_action(
    conn: sqlite3.Connection, step_id: int, action: str, body: dict[str, Any], actor: str
) -> dict[str, Any]:
    """The user's controls on one step, and the agents' done, dismiss, withdraw, yield and return.

    The user's controls (USER_ACTIONS) stay until the user changes them; no agent can set
    or undo them. `take` gives a ready-next step a place now, first in the queue (SPEC NEXT-36);
    when that puts the queue over QUEUE_LIMIT, its last step that the user is not on goes back to
    ready next. `withdraw` takes an open step out of the queue until an agent
    puts it again; `yield` swaps a queued step with the strongest ready-next step,
    which must outrank it (409 otherwise); the yielded step keeps its text;
    a step the user took or opened in its place, one whose time runs (`expires_at`) and one holding the
    user's unsent words keep their places (409). `return`
    gives a step the user handed to an agent back to ready next (the agent returns
    it, or the user takes it back); closing or withdrawing it ends the hand-off too.
    Any place the action frees goes to the strongest ready-next step. An agent's
    close, withdraw or yield of the step whose timer runs waits until the timer
    stops (`held` says so); the user's action that stops it applies what waited.
    Only the user's finish closes a finish step (SPEC CONTROL-17): an agent's done or
    dismiss on one the user handed it returns it to the user (`returned` says so, and
    the note becomes the step's check note), and on any other it is refused. An agent
    returns a finish step the user handed it only with a note on what was done
    (`_require_done_note`, CONTROL-15), and does not withdraw it; an agent's note on a return
    is the step's check note. A returned step opens with the agent's reply to the user's message
    (`_answer_on_step`, NEXT-37).
    """
    if action not in USER_ACTIONS | AGENT_ACTIONS:
        raise NotFound(f"unknown action {action!r}")
    if action in USER_ACTIONS and actor != "user":
        raise Forbidden(f"only {user_name()} can {action} a step; agents can mark it done, dismiss or withdraw it")
    if action == "snooze" and "until" not in body:
        raise Invalid("snooze needs until: a time, or null to wake the step now")
    if "item_id" in body and action != "reopen":
        raise Invalid("item_id goes only with reopen")
    if "note" in body and action not in ("done", "dismiss", "return"):
        raise Invalid("a note goes only with done, dismiss or return")
    now_moment = datetime.now(UTC)
    now = _iso(now_moment)
    stopped = None
    returned = False
    with db.transaction(conn):
        step = get_step(conn, step_id)
        expected_item = body.get("item_id")
        if action == "reopen" and expected_item is None and step["closes"] and step["merged_from"] is not None:
            # Older pages omit the owner. Merging a closed step renames its need; its close still records the old one.
            closed = conn.execute(
                "SELECT need FROM events WHERE step_id = ? AND kind IN ('step.done', 'step.dismiss')"
                " ORDER BY id DESC LIMIT 1", (step_id,),
            ).fetchone()
            if closed is None or closed["need"] != step["need"]:
                expected_item = step["merged_from"]
        if expected_item is not None and step["item_id"] != expected_item:
            raise Conflict(f"step {step_id} moved from item {expected_item} to item {step['item_id']}")
        finishing = rank.finishing(step) and step["status"] == "open" and not step["withdrawn_at"]
        if actor != "user" and action in ("done", "dismiss") and finishing:
            if step["handoff_message_id"] is None:
                raise Forbidden(
                    f"step {step_id} asks {user_name()} to finish item {step['item_id']}. Only {user_name()}'s press"
                    " closes a task. Withdraw the step when work is left."
                )
            action, returned = "return", True
        if actor != "user" and action == "return" and finishing and step["handoff_message_id"] is not None:
            _require_done_note(conn, step, body.get("note", ""))
        if actor != "user" and action == "return" and step["handoff_message_id"] is not None and step["status"] == "open":
            _answer_on_step(conn, step, actor, body.get("note", ""), now)
        if actor != "user" and action == "withdraw" and finishing and step["handoff_message_id"] is not None:
            raise Forbidden(_keep_handed_finish(conn, step))
        if actor != "user" and action == "return" and body.get("note"):
            conn.execute(
                "UPDATE steps SET checked_at = ?, checked_by = ?, check_note = ? WHERE id = ?",
                (now, actor, body.get("note", ""), step_id),
            )
        # An agent's close of the item's last open step that would leave shipped work with no next move is refused
        # before it is held, so the agent hears it (SPEC STATE-5). A withdrawn step held nothing.
        if actor.startswith("agent:") and action in ("done", "dismiss") and step["status"] == "open" and not step["withdrawn_at"]:
            item = get_item(conn, step["item_id"])
            if _shipped_untended(conn, item, step_id):
                holder = None
                if step["handoff_message_id"] is not None:
                    asked = get_message(conn, step["handoff_message_id"])
                    if not confirm_delivery(conn, asked):
                        raise Invalid(UNREACHED.format(user=user_name(), step=step_id))
                    holder = asked["session_id"] or UNKNOWN_HOLDER
                _refuse_untended(conn, item, f"Closing step {step_id} leaves item {item['id']}", False, step_id, holder)
        if actor != "user" and action in HELD_ACTIONS and _waits(conn, step_id):
            return step | {"held": _hold(conn, step_id, "step_action", actor, {"action": action, "body": body})}
        # An agent closes a withdrawn step whose need is gone for good, without bringing it back to the user's
        # queue first; the user's click on a card that was withdrawn meanwhile is stale.
        if step["withdrawn_at"] and (actor == "user" or action not in ("done", "dismiss")):
            raise Conflict(
                f"step {step_id} was withdrawn by {step['updated_by']}; it returns when an agent puts it again,"
                " and an agent's done or dismiss closes it"
            )
        if action == "reopen":
            if step["status"] == "open":
                raise Conflict(f"step {step_id} is already open")
            conn.execute("UPDATE steps SET status = 'open', closed_at = NULL WHERE id = ?", (step_id,))
            _give_back_places(conn, [step_id], rank.parse_time(step["closed_at"]), now_moment)  # ty: ignore[invalid-argument-type]
        elif step["status"] != "open":
            raise Conflict(f"step {step_id} is {step['status']}")
        elif action == "withdraw":
            if _snoozed(step, now_moment):
                raise Conflict(f"step {step_id} has {user_name()}'s snooze; update its text instead")
            conn.execute(
                "UPDATE steps SET withdrawn_at = ?, queued_at = NULL, handoff_message_id = NULL, held_at = NULL WHERE id = ?",
                (now, step_id),
            )
        elif action == "take":
            ranked = _ranked_open(conn, _items_with_open_steps(conn), now_moment)
            if step_id not in {other["id"] for other in ranked["ready_next"]}:
                raise Conflict(f"step {step_id} is no longer waiting for a place in Inbox")
            _take_place(conn, step_id, now_moment)
        elif action == "yield":
            queued = _ranked_open(conn, _items_with_open_steps(conn), now_moment)["queue"]
            if step_id not in {other["id"] for other in queued}:
                raise Conflict(f"step {step_id} has no place in {user_name()}'s queue")
            if rank.taken(step):
                raise Conflict(f"{user_name()} took step {step_id} to the top of their queue; it keeps its place")
            if rank.expiring(step, now_moment):
                raise Conflict(f"step {step_id} is useful only until {step['expires_at']}; it keeps its place until then")
            # A yield of a step whose timer ran applies once the user pauses it (SWEEP-19); one they opened or
            # answered in keeps its place until they press Resorted (NEXT-16).
            if step["held_at"] and step_id in _started_in_place(conn):
                raise Conflict(f"{user_name()} opened step {step_id} in its place; it keeps its place")
            if step_id in _with_draft(conn):
                raise Conflict(f"step {step_id} holds words {user_name()} typed and has not sent; it keeps its place")
            conn.execute("UPDATE steps SET queued_at = NULL WHERE id = ?", (step_id,))
            # A swap, so it works while the queue holds more than QUEUE_LIMIT (woken snoozes, reopened steps).
            ready = _ordinary_first(_ranked_open(conn, _items_with_open_steps(conn), now_moment)["ready_next"])
            if ready[0]["id"] == step_id:
                raise Conflict(f"no ready-next step outranks step {step_id}; it keeps its place")
            conn.execute("UPDATE steps SET queued_at = ?, taken_at = NULL WHERE id = ?", (now, ready[0]["id"]))
        elif action in ("done", "dismiss"):
            status = "done" if action == "done" else "dismissed"
            conn.execute(
                "UPDATE steps SET status = ?, closed_at = ?, handoff_message_id = NULL, withdrawn_at = NULL WHERE id = ?",
                (status, now, step_id),
            )
            if actor != "user":
                _record_closure(conn, "step", step_id, step["item_id"], status, actor, now, body.get("note", ""))
        elif action == "return":
            if step["handoff_message_id"] is None:
                raise Conflict(f"step {step_id} is not with an agent")
            if actor == "user" and _set_aside_unsent(conn, step["handoff_message_id"], now):
                stopped = get_message(conn, step["handoff_message_id"])
            # The user's Take back puts the step at the top of their queue, as a take; an agent's return takes a
            # place by the step's score, as any step does (SPEC RANK-18), unless its time runs (SPEC NEXT-60).
            conn.execute("UPDATE steps SET handoff_message_id = NULL WHERE id = ?", (step_id,))
            if actor == "user":
                _take_place(conn, step_id, now_moment)
            else:
                _hold_for_mic(conn, step_id, now_moment)
                if rank.expiring(step, now_moment):
                    _place_expiring(conn, step_id, now_moment)
        elif action == "snooze":
            conn.execute(
                "UPDATE steps SET snoozed_until = ?, snooze_reason = NULL, held_at = CASE WHEN ? IS NULL THEN held_at END WHERE id = ?",
                (body["until"], body["until"], step_id),
            )
            if body["until"] is None and _snoozed(step, now_moment):
                # Woken early, as Undo after Snooze does: the step left the queue at its last snooze.
                slept = conn.execute(
                    "SELECT MAX(at) FROM events WHERE step_id = ? AND kind IN ('step.snooze', 'step.no_mic')", (step_id,)
                ).fetchone()[0]
                if slept:
                    _give_back_places(conn, [step_id], rank.parse_time(slept), now_moment)  # ty: ignore[invalid-argument-type]
        if action in ("done", "dismiss", "withdraw") or (action == "snooze" and body["until"] is not None):
            _stop_timer(conn, step_id, action, now)
        conn.execute("UPDATE steps SET updated_at = ?, updated_by = ? WHERE id = ?", (now, actor, step_id))
        patterns.record_step(conn, action, actor, get_step(conn, step_id))
        if actor == "user" and (action in ("done", "dismiss") or (action == "snooze" and body["until"] is not None)):
            _resort_after_close(conn, now_moment, _in_queue(step, now_moment))
        else:
            fill_queue(conn, now_moment)
        if action == "return" and actor != "user":
            _swap_places(conn, now_moment)
        step = get_step(conn, step_id)
    if actor == "user":
        release_held(conn)
    if returned:
        step["returned"] = (
            f"step {step_id} is back in {user_name()}'s queue. Only {user_name()} finishes item {step['item_id']}, by"
            " pressing Task done, a closing answer or Close."
        )
    if action == "return":
        # Take back says what became of the message: `stopped` when it had not gone yet, and
        # `unsent` the words of a stopped message of the user's own, which the page puts back in the reply box,
        # and `unsent_to` where they were going, which the box writes to again: the session, or the checkout and
        # picks a new session was to start with.
        step["stopped"] = stopped is not None
        own = stopped is not None and stopped["author"] == "user"
        step["unsent"] = _own_words(stopped) if own else None
        step["unsent_to"] = {
            "session_id": stopped["session_id"], "new_cwd": stopped["new_cwd"], "provider": stopped["provider"],
            "options": stopped["new_options"],
        } if own else None
        # and `unsent_images` the ids of the images it carried, still on the item, which go back above the box.
        step["unsent_images"] = stopped["images"] if own else []
        # and `unsent_files` the metadata of the files it carried, which go back above the box too.
        step["unsent_files"] = message_files(conn, stopped) if own else []
    return step


# How long a hand-off the user sent waits for Take back at most (SPEC MSG-8). The page releases it sooner, once its
# notice with Take back is gone (8 s, longer while the pointer rests on it); this limit covers a page that
# closed meanwhile.
TAKE_BACK_LIMIT = timedelta(seconds=60)


def hand_off_step(
    conn: sqlite3.Connection, step_id: int, text: str, target: dict[str, Any], images: list[int], files: list[int],
    checkouts_dir: Path,
) -> dict[str, Any]:
    """The user's message hands the step to an agent; the step leaves the user's queue and ready next.

    `target` is {session_id, new_cwd}, both None for the step's own session. `images` and `files`: ids of images and files
    on the step's item that go with the words (attach_message_images, attach_message_files).
    Its place goes to the strongest ready-next step, and what agents did to it
    while its timer ran applies now. It stays with the agent until someone
    closes, withdraws or returns it.
    The message waits for Take back (SPEC MSG-8): the page releases it once its
    notice with Take back is gone (`release_message`), and the wake loop at
    TAKE_BACK_LIMIT after the hand-off (delivery.take_back_due). Returns the
    queued message.
    """
    with db.transaction(conn):
        message = hand_off(conn, step_id, "user", text, target, checkouts_dir, "hand_off")
        message = attach_message_images(conn, message, images)
        message = attach_message_files(conn, message, files)
        reopened = reopen_for_message(conn, message["item_id"])
        until = _iso(datetime.now(UTC) + TAKE_BACK_LIMIT)
        conn.execute("UPDATE messages SET take_back_until = ? WHERE id = ?", (until, message["id"]))
    release_held(conn)
    return get_message(conn, message["id"]) | {"reopened": reopened}


def release_message(conn: sqlite3.Connection, message_id: int) -> bool:
    """End a hand-off's wait for Take back (SPEC MSG-8). True when the message is now free to go; false when
    it no longer waited for Take back: the user took the step back, or it was released before. From
    the release on it waits for its turn (`waits_since`), so a later prompt checked before it goes still waits
    behind it (`delivery._older_waits`)."""
    get_message(conn, message_id)
    released = conn.execute(
        "UPDATE messages SET take_back_until = NULL, waits_since = COALESCE(waits_since, ?)"
        " WHERE id = ? AND state = 'queued' AND take_back_until IS NOT NULL",
        (db.now_iso(), message_id),
    )
    return released.rowcount == 1


def hold_message(conn: sqlite3.Connection, message_id: int) -> bool:
    """The user is still writing more for a hand-off whose notice with Take back shows (SPEC MSG-10): its wait for
    Take back starts again. True while it still waited; false once it was released, taken back or sent."""
    get_message(conn, message_id)
    held = conn.execute(
        "UPDATE messages SET take_back_until = ? WHERE id = ? AND state = 'queued' AND take_back_until IS NOT NULL",
        (_iso(datetime.now(UTC) + TAKE_BACK_LIMIT), message_id),
    )
    return held.rowcount == 1


def add_follow_up(conn: sqlite3.Connection, message_id: int, text: str, checkouts_dir: Path) -> dict[str, Any]:
    """The user adds to a message they sent, from the notice with Take back (SPEC MSG-10). While the first message
    has not gone, the follow-up joins its end, so the session reads both as one message, in order. Once it went,
    the follow-up goes as a new message to the session the first one reached, and delivery keeps it after the
    first. Returns the message that carries the follow-up, with `joined` saying which happened and `reopened` whether
    it took a finished task up again."""
    if not text.strip():
        raise Invalid("the follow-up is empty")
    until = _iso(datetime.now(UTC) + TAKE_BACK_LIMIT)
    # One transaction, so a failure part way (a locked database at the event) leaves the text as it was and the
    # page's repeat of the action adds the follow-up once, and a Take back before it is seen here.
    with db.transaction(conn):
        first = get_message(conn, message_id)
        if first["author"] != "user":
            raise Invalid(f"message {message_id} is {first['author']}'s; the user adds only to their own messages")
        if first["dismissed_at"] is not None:
            raise Conflict(f"message {message_id} was not sent: {first['detail'] or 'it was set aside'}")
        # On a hand-off that carries page comments or choices the follow-up joins the user's words, before them, so
        # Take back puts all of them back in the reply box (`_own_words`).
        own = _own_words(first)
        joined_text = "\n\n".join(part for part in (own, text.strip(), first["page_answers"]) if part)
        joined = conn.execute(
            "UPDATE messages SET text = ?, take_back_until = CASE WHEN take_back_until IS NULL THEN NULL ELSE ? END"
            " WHERE id = ? AND state = 'queued'",
            (joined_text, until, message_id),
        ).rowcount == 1
        if joined:
            carrier = get_message(conn, message_id)
        else:
            first = get_message(conn, message_id)
            if first["session_id"] is None:
                # A new session's first message that failed, or is still starting it, names no session to follow.
                raise Conflict(f"message {message_id} has not reached a session: {first['detail'] or first['state']}")
            target = {"item_id": first["item_id"], "step_id": first["step_id"], "session_id": first["session_id"], "new_cwd": None}
            carrier = create_message(conn, "user", text.strip(), target, checkouts_dir)
        reopened = first["item_id"] is not None and reopen_for_message(conn, first["item_id"])
        patterns.record(conn, "message.followed_up", "user", first["item_id"], first["step_id"], None,
                        {"message_id": message_id, "joined": joined})
    return carrier | {"joined": joined, "reopened": reopened}


def _takes_page_answers(conn: sqlite3.Connection, step_id: int) -> bool:
    """Whether page comments or choices wait to go with the user's next answer to the step (`hand_off`)."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM page_comments WHERE step_id = ? AND state = 'unsent')"
        " OR EXISTS (SELECT 1 FROM page_choices WHERE step_id = ? AND message_id IS NULL)",
        (step_id, step_id),
    ).fetchone()[0] == 1


def check_open_for_hand_off(step: dict[str, Any]) -> None:
    if step["status"] != "open" or step["withdrawn_at"]:
        raise Conflict(f"step {step['id']} is not open")
    if step["handoff_message_id"] is not None:
        raise Conflict(f"step {step['id']} is already with an agent; take it back first")


def hand_off(
    conn: sqlite3.Connection,
    step_id: int,
    author: str,
    text: str,
    target: dict[str, Any],
    checkouts_dir: Path,
    action: str,
    *,
    completing: bool = False,
) -> dict[str, Any]:
    """Hand the step over with a message, inside the caller's transaction; `action` names the step event.

    The user's own message (`hand_off`), or Cockpit's after the user pressed Run or Allow on the step. The user's
    message carries their unsent page comments on the step after their words (SPEC NEXT-38), and marks them sent.
    """
    now = datetime.now(UTC)
    step = get_step(conn, step_id)
    check_open_for_hand_off(step)
    if author == "user" and step["signin"] is not None and SIGNIN_CALLBACK.search(text):
        raise Invalid(
            "That is the sign-in address. Paste it into the sign-in box on the card: Cockpit finishes the sign-in"
            " from there and keeps the address out of messages."
        )
    comments = db.rows(conn.execute(
        "SELECT * FROM page_comments WHERE step_id = ? AND state = 'unsent' ORDER BY page_id, id", (step_id,)
    ).fetchall()) if author == "user" else []
    choices = db.rows(conn.execute(
        "SELECT * FROM page_choices WHERE step_id = ? AND message_id IS NULL ORDER BY page_id, name", (step_id,)
    ).fetchall()) if author == "user" else []
    added = []
    if comments:
        count = f"{len(comments)} page comment{'s' if len(comments) > 1 else ''}"
        added += [f"{user_name()}'s {count} {COMMENTS_HEADER_END}", _comment_lines(conn, comments)]
    if choices:
        added += [f"{user_name()}'s choices {CHOICES_HEADER_END}", _choice_lines(conn, choices)]
    page_answers = "\n\n".join(added) or None
    pick = _answer_pick(step, text) if author == "user" else None
    text = "\n\n".join(part for part in (text.strip(), page_answers) if part)
    message = create_message(conn, author, text, target | {"item_id": step["item_id"], "step_id": step_id}, checkouts_dir)
    conn.execute("UPDATE messages SET hands_off = 1, page_answers = ? WHERE id = ?", (page_answers, message["id"]))
    if comments:
        conn.execute(
            f"UPDATE page_comments SET state = 'sent', message_id = ?, updated_at = ? WHERE id IN ({','.join('?' * len(comments))})",
            (message["id"], _iso(now), *[comment["id"] for comment in comments]),
        )
    if choices:
        conn.execute(
            "UPDATE page_choices SET message_id = ? WHERE step_id = ? AND message_id IS NULL", (message["id"], step_id)
        )
    conn.execute(
        "UPDATE steps SET handoff_message_id = ?, queued_at = NULL, held_at = NULL, updated_at = ?, updated_by = 'user'"
        " WHERE id = ?",
        (message["id"], _iso(now), step_id),
    )
    _stop_timer(conn, step_id, action, _iso(now))
    if pick is not None:
        pick["seconds"] = _timer_seconds(conn, step_id)
        conn.execute("UPDATE messages SET answer_pick = ? WHERE id = ?", (json.dumps(pick), message["id"]))
    patterns.record_step(conn, action, "user", get_step(conn, step_id))
    # Task done resorts once, after the item's other steps close (`finish_item`), so the step listed second leads.
    if not completing:
        _resort_after_close(conn, now, _in_queue(step, now))
    # When handing a step off to stay open (not during Task done completion, which closes the item before held
    # merges release), apply edits held while this step's timer ran atomically inside the hand-off transaction and
    # capture the resulting version as return_baseline without moving step_version (NEXT-17).
    if not completing:
        changes = db.rows(conn.execute("SELECT * FROM held_changes WHERE step_id = ? ORDER BY id", (step_id,)).fetchall())
        if changes:
            conn.execute("DELETE FROM held_changes WHERE step_id = ?", (step_id,))
            for change in changes:
                _apply_held(conn, change)
    baseline = conn.execute("SELECT MAX(id) FROM step_versions WHERE step_id = ?", (step_id,)).fetchone()[0]
    conn.execute("UPDATE messages SET return_baseline = ? WHERE id = ?", (baseline, message["id"]))
    return get_message(conn, message["id"])


def _answer_pick(step: dict[str, Any], text: str) -> dict[str, Any] | None:
    """The step's offered answer that the user's words are, word for word, such as a pressed answer button (SPEC
    MSG-21): its number on the card and every answer offered; None for words of the user's own."""
    offered = [answer["text"] for answer in step["answers"]]
    if text.strip() not in offered:
        return None
    return {"number": offered.index(text.strip()) + 1, "offered": offered}


def _timer_seconds(conn: sqlite3.Connection, step_id: int) -> int:
    """The seconds the step's stopped timer spans add up to."""
    return conn.execute(
        "SELECT COALESCE(SUM(strftime('%s', ended_at) - strftime('%s', started_at)), 0) FROM time_spans"
        " WHERE step_id = ? AND ended_at IS NOT NULL",
        (step_id,),
    ).fetchone()[0]


# The user's Archive on a session's last open step (SPEC SESSION-4). Cockpit tells the session, which reads it
# once its turn is over and finishes up; then Cockpit stops it (delivery.archives_due). A stopped session
# whose turn ended done leaves the main view of `claude agents`, and Cockpit leaves it out of Sessions. Its
# conversation stays, and a message brings it back: the sweep checks each archive and sends that message
# when work is left (recent_archives).
ARCHIVE_PENDING = "a.stopped_at IS NULL AND a.cancelled_at IS NULL AND a.revived_at IS NULL AND a.failure = ''"


def archive_text(step_id: int) -> str:
    return (
        f"{user_name()} archived step {step_id}, your last open step on Cockpit, so Cockpit archives this session."
        " Once this turn is over, Cockpit stops the session, and it leaves the main view of Cockpit and of"
        " `claude agents`. The conversation stays, and a later message brings the session back.\n\n"
        "Use this turn to finish up. Commit and push your work only as the task allows, and bring your Cockpit item up to date. End the"
        f" turn without a question for {user_name()}.\n\n"
        "When work that needs this session is left, such as a PR waiting on CI or a review, say so in your item's"
        " summary. The sweep checks every archived session and sends it a message when its work needs it. Put a"
        f" step if {user_name()} has to act on it."
    )


def pending_archive(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    return db.row(
        conn.execute(
            f"SELECT a.* FROM session_archives a WHERE a.session_id = ? AND {ARCHIVE_PENDING} ORDER BY a.id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    )


def get_archive(conn: sqlite3.Connection, archive_id: int) -> dict[str, Any]:
    archive = db.row(conn.execute("SELECT * FROM session_archives WHERE id = ?", (archive_id,)).fetchone())
    if archive is None:
        raise NotFound(f"no session archive {archive_id}")
    return archive


def archive_session(
    conn: sqlite3.Connection, session: Session, step: dict[str, Any], checkouts_dir: Path, text: str,
    told: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Record the user's archive of the session, inside the caller's transaction. `told` is a message the
    session gets anyway that says so (a closing answer, SPEC CONTROL-15): Cockpit stops the session once its
    turn on that message is over, and returns None. Otherwise a running session gets Cockpit's message with
    `text`: returns it, queued to wait for the session's turn. A stopped session is archived as it is, without
    a message that would restart it and reread its conversation (SPEC SESSION-28); the sweep's check of
    archives finds a stopped session whose work was left unfinished. Returns None then, and when an archive of
    the session is already pending."""
    if pending_archive(conn, session.session_id) is not None:
        return None
    now = db.now_iso()
    message = None
    if told is None and session.alive:
        message = cockpit_prompt(conn, session.session_id, step["id"], text, checkouts_dir)
    waits_on = told or message
    conn.execute(
        "INSERT INTO session_archives (session_id, step_id, message_id, asked_at, stopped_at) VALUES (?, ?, ?, ?, ?)",
        (session.session_id, step["id"], waits_on["id"] if waits_on else None, now, None if waits_on else now),
    )
    patterns.record(
        conn, "session.archived", "user", step["item_id"], step["id"], step["need"],
        {"session_id": session.session_id, "told": waits_on is not None},
    )
    return message


def cockpit_prompt(
    conn: sqlite3.Connection, session_id: str, step_id: int, text: str, checkouts_dir: Path
) -> dict[str, Any]:
    """Cockpit's message to a session about the user's action on a step. Like the user's own messages, it waits
    for the session's turn to end, so the session reads it before Cockpit stops it."""
    message = create_message(conn, "cockpit", text, {"session_id": session_id, "step_id": step_id}, checkouts_dir)
    conn.execute("UPDATE messages SET as_prompt = 1 WHERE id = ?", (message["id"],))
    return get_message(conn, message["id"])


# Complete task and Close item (SPEC CONTROL-15): the user's one action that ends an item. Complete moves it
# to stage done, Close archives it with the user's reason; both close every open step of the item, and the
# item's lamp leaves the status lights. The step's session hears it and, on its last open step, is archived
# as under SESSION-4. Each finish keeps what it changed, so Undo (`reopen_item`) puts it all back.
FINISH_HOWS = ("complete", "close")
# The most tasks one step lists to close (SPEC CONTROL-23).
CLOSES_MAX = 50


def finish_text(how: str, item: dict[str, Any], reason: str, archiving: bool) -> str:
    """Cockpit's message to the session when the user completed or closed its item without an answer."""
    did = (
        f"{user_name()} completed item {item['id']}, {item['title']}, on Cockpit. Cockpit closed its steps and moved"
        " it to stage done."
        if how == "complete"
        else f"{user_name()} closed item {item['id']}, {item['title']}, on Cockpit. Cockpit closed its steps and"
        f" archived the item. {user_name()}'s reason: {reason}"
    )
    then = (
        " Once this turn is over, Cockpit stops and archives this session, and it leaves the main view of Cockpit"
        " and of `claude agents`. The conversation stays, and a later message brings the session back."
        if archiving
        else ""
    )
    return (
        f"{did}{then}\n\n"
        "Use this turn to finish up. Commit and push your work only as the task allows, and end the turn without a"
        f" question for {user_name()}. If work on the item is left after all, such as a PR still waiting on CI or a"
        f" release, put that work on a new item that links this one, item {item['id']}. This item stays closed. Put a"
        f" step there if {user_name()} has to act on it."
    )


CLOSED_TASKS_NOTICE = " pressed Close on your list of tasks on step {step_id},"


def closed_tasks_text(
    conn: sqlite3.Connection, step: dict[str, Any], finished: list[int], refused: list[dict[str, Any]]
) -> str:
    """Cockpit's message to the session whose list of tasks to close (SPEC CONTROL-23) the user pressed: which
    tasks closed, which Cockpit refused and why, and which the user left unticked."""
    def named(item_id: int) -> str:
        found = conn.execute("SELECT title FROM items WHERE id = ?", (item_id,)).fetchone()
        return f"item {item_id}, {found['title']}" if found else f"item {item_id}, no longer on Cockpit"

    done = set(finished) | {entry["item_id"] for entry in refused}
    notice = CLOSED_TASKS_NOTICE.format(step_id=step["id"])
    parts = [f"{user_name()}{notice} and Cockpit completed these:"]
    parts += [f"- {named(item_id)}" for item_id in finished]
    if refused:
        parts += ["Cockpit kept these open, since they changed after you listed them:"]
        parts += [f"- {named(entry['item_id'])}: {entry['error']}" for entry in refused]
    kept = [entry["item_id"] for entry in step["closes"] or [] if entry["item_id"] not in done]
    if kept:
        parts += [f"{user_name()} unticked these, so they stay open:"]
        parts += [f"- {named(item_id)}" for item_id in kept]
    parts.append(
        f"Each completed task's session heard it from Cockpit. Cockpit closed step {step['id']}. Undo on"
        f" {user_name()}'s page tries to reopen the tasks and the step. End this turn without a question for {user_name()}."
    )
    return "\n".join(parts)


def undo_closed_tasks(
    conn: sqlite3.Connection, step_id: int, closed_at: str, unconfirmed: list[int] | None, moved_to: int | None,
    checkouts_dir: Path,
) -> dict[str, Any] | None:
    """Report that Undo reopened its list card, or that the card stays closed because it moved to item `moved_to`,
    and name any task reopen requests the page could not confirm. `unconfirmed` is None when an older page sent no
    report, so the text says nothing about the tasks.

    Replace a queued close notice with the outcome when needed. If all requests succeeded, the card reopened and the
    close notice still waits, setting it aside is enough. Return any new message for delivery.
    """
    told = conn.execute(
        "SELECT id, state, session_id FROM messages WHERE step_id = ? AND author = 'cockpit' AND as_prompt = 1"
        " AND created_at >= ? AND instr(text, ?) > 0 ORDER BY id DESC LIMIT 1",
        (step_id, closed_at, CLOSED_TASKS_NOTICE.format(step_id=step_id)),
    ).fetchone()
    if told is None or told["session_id"] is None:
        return None
    if told["state"] == "queued":
        _set_aside_unsent(conn, told["id"], _iso(datetime.now(UTC)))
        if not unconfirmed and moved_to is None:
            return None
    elif told["state"] not in ("sending", "sent"):
        return None
    text = (
        f"{user_name()} reopened the card on step {step_id} using Undo." if moved_to is None
        else f"{user_name()} pressed Undo on the close of your list on step {step_id}. The card stays closed, since"
        f" step {step_id} moved to item {moved_to}."
    )
    if unconfirmed:
        items = ", ".join(f"item {item_id}" for item_id in dict.fromkeys(unconfirmed))
        text += f" Undo could not confirm reopening {items}."
    elif unconfirmed is not None:
        text += " The tasks on it are open again."
    return cockpit_prompt(conn, told["session_id"], step_id, text, checkouts_dir)


def get_finish(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """The item's latest finish that still holds, or None."""
    return db.row(
        conn.execute(
            "SELECT * FROM item_finishes WHERE item_id = ? AND reopened_at IS NULL ORDER BY id DESC LIMIT 1", (item_id,)
        ).fetchone()
    )


def _finish_archive(conn: sqlite3.Connection, finish: dict[str, Any]) -> dict[str, Any] | None:
    """The session archive the finish asked for, unless it was called off."""
    return db.row(
        conn.execute(
            "SELECT * FROM session_archives WHERE step_id = ? AND cancelled_at IS NULL AND asked_at >= ?"
            " ORDER BY id DESC LIMIT 1",
            (finish["step_id"], finish["at"]),
        ).fetchone()
    )


def _retire_finish(conn: sqlite3.Connection, finish: dict[str, Any], now: str, why: str) -> None:
    """The item's work went on after `finish`: its stage moved back or it was unarchived and the user finishes it
    again, or the user's message took it up again. Undo no longer puts the old finish back. Its archive, while still
    to happen, is called off, and Cockpit's message that announced it is set aside while it still waits, so a new
    finish archives the session and tells it, and that finish's Undo calls both off. `why` ends "Not sent: <user>
    ..." and the dismissal's reason."""
    conn.execute("UPDATE item_finishes SET reopened_at = ? WHERE id = ?", (now, finish["id"]))
    archive = _finish_archive(conn, finish)
    if archive is not None and archive["stopped_at"] is None and archive["revived_at"] is None and not archive["failure"]:
        conn.execute("UPDATE session_archives SET cancelled_at = ? WHERE id = ?", (now, archive["id"]))
    if finish["message_id"] is None:
        return
    told = get_message(conn, finish["message_id"])
    if told["author"] != "cockpit":
        return  # the user's closing answer goes as the user sent it
    updated = conn.execute(
        "UPDATE messages SET state = 'failed', detail = ?, dismissed_at = ?, dismissed_by = 'user', dismiss_reason = ?,"
        " take_back_until = NULL WHERE id = ? AND state = 'queued'",
        (
            f"Not sent: {user_name()} {why}.",
            now,
            f"{user_name()} {why}",
            told["id"],
        ),
    )
    if updated.rowcount:
        patterns.record(
            conn, "message.dismissed", "user", told["item_id"], told["step_id"], None,
            {"message_id": told["id"], "reason": f"{user_name()} {why}"},
        )


def finish_item(
    conn: sqlite3.Connection, item_id: int, step_id: int, how: str, answer: str | None, note: str, images: list[int],
    files: list[int], reason: str, seen_session: str | None, session: Session | None, checkouts_dir: Path,
) -> dict[str, Any]:
    """The user completes or closes the item (SPEC CONTROL-15) from its open step `step_id`.

    `answer` is the text of one of the step's closing answers, and `note` the last message the user typed in
    the step's reply box before Task done ("" for none): either goes to the step's session as the user's
    message, which waits for Take back like any hand-off (SPEC MSG-8) and tells the session that it completed
    the item. `images` and `files`: ids of images and files on the item that go with the last message
    (attach_message_images, attach_message_files, SPEC MSG-18), so they need one. Close needs a reason and takes neither. `seen_session` is the step's session as the
    user's page showed it, checked again inside the transaction (`check_seen_target`), so the answer and the
    archive reach the session shown. `session` is the step's session as Cockpit lists it, None when there is none
    to tell (or it is the sweep's): with no other open steps it is archived as under
    SESSION-4, after its turn on the answer or on Cockpit's message; otherwise Cockpit's message only tells it.
    Returns {item, steps (the ids it closed), message (the answer), send (Cockpit's message to deliver now),
    session_end ({name, how: archiving|kept, other_steps}, or None)}.
    """
    if how not in FINISH_HOWS:
        raise Invalid(f"how is one of {', '.join(FINISH_HOWS)}")
    if how == "close" and not reason.strip():
        raise Invalid("closing an item needs a reason")
    if (answer is not None or note.strip()) and how != "complete":
        raise Invalid("a closing answer or last message completes the item; Close item takes a reason instead")
    if answer is not None and note.strip():
        raise Invalid("a closing answer is the last message; send one or the other")
    if images and not note.strip():
        raise Invalid("images go with a last message; write one, or remove the images")
    if files and not note.strip():
        raise Invalid("files go with a last message; write one, or remove the files")
    now_moment = datetime.now(UTC)
    now = _iso(now_moment)
    with db.transaction(conn):
        item = get_item(conn, item_id)
        earlier = get_finish(conn, item_id)
        if item["archived"] or (earlier is not None and earlier["how"] == "complete" and item["stage"] == "done"):
            raise Conflict(f"item {item_id} is already {'closed' if item['archived'] else 'complete'}")
        if earlier is not None:
            _retire_finish(conn, earlier, now, "finished the item again, and that finish tells the session")
        step = get_step(conn, step_id)
        if step["item_id"] != item_id:
            raise Invalid(f"step {step_id} belongs to item {step['item_id']}, not item {item_id}")
        if step["status"] != "open" or step["withdrawn_at"]:
            raise Conflict(f"step {step_id} is not open")
        assigned_session = target_session(conn, item_id, step_id)
        check_seen_target(step_id, assigned_session, seen_session)
        closing = db.rows(
            conn.execute(
                "SELECT id, queued_at, withdrawn_at, handoff_message_id, snoozed_until FROM steps"
                " WHERE item_id = ? AND status = 'open'"
                " ORDER BY id",
                (item_id,),
            ).fetchall()
        )
        message = None
        if answer is not None and not any(choice["text"] == answer and choice["closes"] for choice in step["answers"]):
            raise Invalid(f"step {step_id} has no closing answer {answer!r}")
        said = answer if answer is not None else note.strip()
        # Task done with no words still answers the step, so the page comments and choices waiting for that answer
        # go with it, and the session reads them (SPEC NEXT-38, NEXT-48). With no session to read them, or
        # with the step already with its session, they stay on the pages and the finish goes on.
        carries = (how == "complete" and step["handoff_message_id"] is None and assigned_session is not None
                   and _takes_page_answers(conn, step_id))
        # An unassigned closing answer goes to the sweeper below. A typed last message with no session to read it
        # is still refused, so the page gives the words back.
        if (said and (assigned_session is not None or answer is None)) or carries:
            target = {"session_id": None, "new_cwd": None}
            message = hand_off(conn, step_id, "user", said, target, checkouts_dir, "hand_off", completing=True)
            until = _iso(now_moment + TAKE_BACK_LIMIT)
            conn.execute("UPDATE messages SET take_back_until = ?, completes = 1 WHERE id = ?", (until, message["id"]))
            message = attach_message_images(conn, get_message(conn, message["id"]), images)
            message = attach_message_files(conn, message, files)
        status = "done" if how == "complete" else "dismissed"
        closed_ids = [record["id"] for record in closing]
        for closed in closed_ids:
            conn.execute(
                "UPDATE steps SET status = ?, closed_at = ?, handoff_message_id = NULL, withdrawn_at = NULL,"
                " queued_at = NULL, updated_at = ?, updated_by = 'user' WHERE id = ?",
                (status, now, now, closed),
            )
            action = "done" if how == "complete" else "dismiss"
            _stop_timer(conn, closed, action, now)
            patterns.record_step(conn, action, "user", get_step(conn, closed))
        before = {name: item[name] for name in ("stage", "waiting_on", "archived", "user_fields")}
        if how == "complete":
            conn.execute(
                "UPDATE items SET done_at = CASE WHEN stage = 'done' THEN done_at ELSE ? END, stage = 'done',"
                " waiting_on = '[]', updated_at = ?, updated_by = 'user' WHERE id = ?",
                (now, now, item_id),
            )
            record_stage(conn, "user", item_id, before["stage"], "done")
        else:
            chosen = sorted(set(item["user_fields"]) | {"archived"})
            conn.execute(
                "UPDATE items SET archived = 1, archived_at = ?, archived_by = 'user', user_fields = ?, updated_at = ?,"
                " updated_by = 'user' WHERE id = ?",
                (now, json.dumps(chosen), now, item_id),
            )
        send = None
        session_end = None
        if session is not None:
            others = other_open_steps(conn, session.session_id, step_id)
            name = shown_session_names(conn, [session])[session.session_id]
            if others:
                if message is None:
                    send = cockpit_prompt(
                        conn, session.session_id, step_id, finish_text(how, item, reason.strip(), False), checkouts_dir
                    )
                session_end = {"name": name, "how": "kept", "other_steps": others}
            else:
                send = archive_session(
                    conn, session, step, checkouts_dir, finish_text(how, item, reason.strip(), True), message
                )
                session_end = {"name": name, "how": "archiving", "other_steps": 0}
        told = message or send
        finished = conn.execute(
            "INSERT INTO item_finishes (item_id, step_id, how, reason, message_id, before_fields, closed_steps, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_id, step_id, how, reason.strip(), told["id"] if told else None,
                json.dumps(before), json.dumps(closing), now,
            ),
        )
        patterns.record(
            conn, "item.completed" if how == "complete" else "item.closed", "user", item_id, step_id, step["need"],
            {"reason": reason.strip(), "answer": answer, "note": note.strip(), "steps": closed_ids},
        )
        if answer is not None and assigned_session is None:
            patterns.record(conn, "sweep.closing_answer", "user", item_id, step_id, step["need"],
                            {"finish_id": finished.lastrowid, "answer": answer})
        _resort_after_close(conn, now_moment, any(_in_queue(other, now_moment) for other in closing))
    release_held(conn)
    return {
        "item": get_item(conn, item_id), "steps": closed_ids, "message": message, "send": send, "session_end": session_end,
    }


def record_stage(conn: sqlite3.Connection, actor: str, item_id: int, before: str | None, after: str | None) -> None:
    """Each stage an item passes through, and who moved it, so time per stage can be read (SPEC TRACK-15)."""
    if after != before:
        patterns.record(conn, "item.stage", actor, item_id, None, None, {"from": before, "to": after})


def reopen_item(conn: sqlite3.Connection, item_id: int, checkouts_dir: Path) -> dict[str, Any]:
    """Undo the user's latest Complete task or Close item on the item: its stage, waiting list and archive go
    back to what they were, the steps it closed reopen in their places, and the session's archive is called
    off. A message that told the session and still waits (for Take back or its turn) is set aside; one that
    reached it gets a second message from Cockpit that says so. Returns {finish, send}: `send` is that
    second message, to deliver now, or None."""
    now_moment = datetime.now(UTC)
    now = _iso(now_moment)
    with db.transaction(conn):
        current = get_item(conn, item_id)
        if current.get("merged_into"):
            raise Conflict(f"item {item_id} was merged into item {current['merged_into']}")
        finish = get_finish(conn, item_id)
        if finish is None:
            raise Conflict(f"item {item_id} has no complete or close to undo")
        before = finish["before_fields"]
        # The finish chose only `archived` for the user; a field the user set since (a priority) stays theirs.
        user_fields = sorted(set(current["user_fields"]) - ({"archived"} - set(before["user_fields"])))
        conn.execute(
            "UPDATE items SET done_at = CASE WHEN ? = 'done' AND stage IS NOT 'done' THEN ? ELSE done_at END, stage = ?,"
            " waiting_on = ?, archived = ?, user_fields = ?, updated_at = ?, updated_by = 'user' WHERE id = ?",
            (
                before["stage"], now, before["stage"], json.dumps(before["waiting_on"]), before["archived"],
                json.dumps(user_fields), now, item_id,
            ),
        )
        record_stage(conn, "user", item_id, current["stage"], before["stage"])
        restored = []
        for closed in finish["closed_steps"]:
            was = closed if isinstance(closed, dict) else {"id": closed}
            step_id = was["id"]
            step = get_step(conn, step_id)
            if step["status"] == "open" or step["closed_at"] != finish["at"]:
                continue
            conn.execute(
                "UPDATE steps SET status = 'open', closed_at = NULL, queued_at = ?, withdrawn_at = ?, handoff_message_id = ?"
                " WHERE id = ?",
                (was.get("queued_at"), was.get("withdrawn_at"), was.get("handoff_message_id"), step_id),
            )
            restored.append(step_id)
            patterns.record_step(conn, "reopen", "user", get_step(conn, step_id))
        # All at once: one restored step's place must not count as a later place against another's.
        _give_back_places(conn, restored, rank.parse_time(finish["at"]), now_moment)  # ty: ignore[invalid-argument-type]
        archive = _finish_archive(conn, finish)
        if archive is not None:
            conn.execute("UPDATE session_archives SET cancelled_at = ? WHERE id = ?", (now, archive["id"]))
        send = None
        if finish["message_id"] is not None:
            told = get_message(conn, finish["message_id"])
            if told["state"] == "queued":
                _set_aside_unsent(conn, told["id"], now)
            elif told["state"] in ("sending", "sent") and told["session_id"] is not None:
                done = "completed" if finish["how"] == "complete" else "closed"
                item = get_item(conn, item_id)
                send = cockpit_prompt(
                    conn, told["session_id"], finish["step_id"],
                    f"{user_name()} undid the {done} item {item_id}, {item['title']}. The item is back at stage"
                    f" {item['stage']} and its steps are open again. Cockpit no longer archives this session."
                    " Carry on as before.",
                    checkouts_dir,
                )
        conn.execute("UPDATE item_finishes SET reopened_at = ? WHERE id = ?", (now, finish["id"]))
        patterns.record(conn, "item.reopened", "user", item_id, finish["step_id"], None, {"how": finish["how"]})
        fill_queue(conn, now_moment)
    return {"finish": finish, "send": send}


def reopen_for_message(conn: sqlite3.Connection, item_id: int) -> bool:
    """The user's message on a finished task takes it up again (SPEC CONTROL-28): the task leaves Finished this week
    for Busy, at stage building with nothing to wait on, whatever stage it ended at, and its session answers on it
    as on any open task (CONTROL-27 refuses a step only while the task is closed). The steps the finish closed stay
    closed, and asks a close left open are withdrawn, so the task is the agents' and not back in the Inbox: the message
    is the new ask, and the session puts again what it still needs. Undo no longer puts the finish back. No change to
    an open task. Returns whether it reopened."""
    return _take_up_again(conn, item_id, "message")


# What the user's Reopen sends the item's session, as the user's own message: fixed words and the numeric ID alone.
REOPENED_TEXT = (
    "I reopened item {item_id} on Cockpit, so it takes your steps again. Post there what you still had for it, or"
    " put a step for me with what is next."
)


def reopen_plainly(conn: sqlite3.Connection, item_id: int, seen_session: str | None, checkouts_dir: Path) -> dict[str, Any]:
    """The user's Reopen on a finished task (SPEC CONTROL-34): it takes the task up again as a message would
    (CONTROL-28), and when the task has a session, sends it REOPENED_TEXT as the user's message, so the task shows in
    Busy while that is on its way. `seen_session` is the primary session the user's page showed (None for none); a
    different one now, or a handover that would pass the message on to another, refuses the press, so the message
    reaches the session shown. Returns {item, send}: `send` is the message to deliver now, or None for a task with no
    session, which then waits with no next move."""
    with db.transaction(conn):
        item = get_item(conn, item_id)
        # A Close that landed after the page drew Reopen wins: a task closed as not needed has Unarchive.
        if item["stage"] != "done" or item["archived"]:
            how = "was closed as not needed" if item["archived"] else "is not finished"
            raise Conflict(f"item {item_id} ({item['title']}) {how}, so Reopen does not apply")
        session_id = item["sessions"][0] if item["sessions"] else None
        if session_id != seen_session:
            raise Conflict(f"item {item_id} has another session since your page showed it; read it again")
        send = None
        if session_id is not None:
            from cockpit.handovers import destination

            # After a handover the session's messages go on to the session that took its work over, which the page
            # did not show.
            if destination(conn, session_id) != session_id:
                raise Conflict(
                    f"item {item_id}'s session handed its work to another session since your page showed it; write the"
                    " task a message instead"
                )
            send = create_message(
                conn, "user", REOPENED_TEXT.format(item_id=item_id), {"session_id": session_id, "item_id": item_id},
                checkouts_dir,
            )
        _take_up_again(conn, item_id, "reopen")
    return {"item": get_item(conn, item_id), "send": send}


def _take_up_again(conn: sqlite3.Connection, item_id: int, by: str) -> bool:
    """reopen_for_message's change, by the user's message or their Reopen (`by`, kept in the history)."""
    item = get_item(conn, item_id)
    if item["merged_into"] is not None:
        main = joined_item(conn, item_id)
        raise Conflict(f"Item {item_id} ({item['title']}) was merged into item {main}. Write on item {main} instead.")
    if not item["archived"] and item["stage"] != "done":
        return False
    now = db.now_iso()
    conn.execute(
        "UPDATE items SET stage = 'building', waiting_on = '[]', archived = 0, user_fields = ?, updated_at = ?,"
        " updated_by = 'user' WHERE id = ?",
        (json.dumps([name for name in item["user_fields"] if name != "archived"]), now, item_id),
    )
    record_stage(conn, "user", item_id, item["stage"], "building")
    asks = db.rows(conn.execute(
        "SELECT * FROM steps WHERE item_id = ? AND status = 'open' AND withdrawn_at IS NULL"
        " AND handoff_message_id IS NULL AND (snoozed_until IS NULL OR snoozed_until <= ?)",
        (item_id, now),
    ).fetchall())
    for ask in asks:
        _stop_timer(conn, ask["id"], "withdraw", now)
        # An agent's change that waited for the step's timer would put the ask back when the timer stops.
        conn.execute("DELETE FROM held_changes WHERE step_id = ?", (ask["id"],))
        conn.execute(
            "UPDATE steps SET withdrawn_at = ?, queued_at = NULL, held_at = NULL, snoozed_until = NULL WHERE id = ?",
            (now, ask["id"]),
        )
        patterns.record_step(conn, "withdraw", "user", get_step(conn, ask["id"]))
    finish = get_finish(conn, item_id)
    if finish is not None:
        reason = {"message": "took the item up again with a message", "reopen": "reopened the item with Reopen"}[by]
        _retire_finish(conn, finish, now, reason)
    patterns.record(
        conn, "item.reopened", "user", item_id, finish["step_id"] if finish else None, None,
        {"how": finish["how"] if finish else "agent", "by": by},
    )
    if asks:
        fill_queue(conn, datetime.now(UTC))
    return True


def cancel_archive(conn: sqlite3.Connection, step_id: int, checkouts_dir: Path) -> dict[str, Any] | None:
    """The user reopened the step their Archive closed, so the archive no longer holds: a stopped session shows
    in Sessions again, and one still to be stopped keeps running. When Cockpit's message already reached the
    session, a second one says so, waiting behind the first; returns that one to send."""
    with db.transaction(conn):
        archive = db.row(
            conn.execute(
                "SELECT * FROM session_archives WHERE step_id = ? AND cancelled_at IS NULL ORDER BY id DESC LIMIT 1",
                (step_id,),
            ).fetchone()
        )
        if archive is None:
            return None
        now = db.now_iso()
        conn.execute("UPDATE session_archives SET cancelled_at = ? WHERE id = ?", (now, archive["id"]))
        step = get_step(conn, step_id)
        patterns.record(
            conn, "session.archive_cancelled", "user", step["item_id"], step_id, step["need"],
            {"session_id": archive["session_id"]},
        )
        if archive["message_id"] is None or archive["stopped_at"] or archive["failure"]:
            return None
        if get_message(conn, archive["message_id"])["state"] == "queued":
            _set_aside_unsent(conn, archive["message_id"], now)
            return None
        return cockpit_prompt(
            conn, archive["session_id"], step_id,
            f"{user_name()} reopened step {step_id}, so Cockpit no longer archives this session. Carry on as before.",
            checkouts_dir,
        )


def end_archive(conn: sqlite3.Connection, archive_id: int, failure: str) -> None:
    """Cockpit stopped the session (`failure` empty) or left it running and says why."""
    with db.transaction(conn):
        archive = get_archive(conn, archive_id)
        conn.execute(
            "UPDATE session_archives SET stopped_at = ?, failure = ? WHERE id = ?",
            (None if failure else db.now_iso(), failure, archive_id),
        )
        step = get_step(conn, archive["step_id"])
        patterns.record(
            conn, "session.archive_failed" if failure else "session.stopped", "cockpit", step["item_id"], step["id"],
            step["need"], {"session_id": archive["session_id"], "failure": failure},
        )


def background_work(
    sessions: list[Session], starts: dict[str, dict[str, Any]], items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """What runs without the user, as the sidebar's Background group lists it (SPEC BG-3): the standing session, the
    sweeper, Cockpit's own sessions, then the open tasks the user fired and forgot, the sweeper started, or that
    repeat (`recurring`, such as a scheduled prompt's run). A row is
    a session (`item_id` None) or an item; an item with a step for the user still shows in Inbox, where the page
    takes it first."""
    def kind_of(session: Session) -> str | None:
        start = starts.get(session.session_id, {})
        if parts.is_standing(session.session_id):
            return "standing"
        if session.name in SWEEP_SESSION_NAMES or start.get("new_name") in SWEEP_SESSION_NAMES:
            return "sweeper"
        return "own" if start.get("author") == "cockpit" and start.get("item_id") is None else None

    rows = [(kind, session) for session in sessions if (kind := kind_of(session))]
    # The sweeper starts a new session now and then: a stopped one shows only while no other does.
    sweepers = [session for kind, session in rows if kind == "sweeper"]
    shown_sweeper = next((session for session in sweepers if session.alive), sweepers[0] if sweepers else None)
    rows = [
        (kind, session) for kind, session in rows
        if (kind == "sweeper" and session is shown_sweeper) or kind == "standing" or (kind == "own" and session.alive)
    ]
    place = {"standing": 0, "sweeper": 1, "own": 2}

    def name_of(kind: str, session: Session) -> str:
        standing = parts.standing()
        if kind == "standing" and standing:
            return standing.name
        return "Sweeper" if kind == "sweeper" else session.name or "Cockpit session"

    def logo_of(kind: str) -> str | None:
        standing = parts.standing()
        return standing.logo if kind == "standing" and standing else None

    started = {start["item_id"] for start in starts.values() if start["author"] == AGENT_SWEEP}

    def task_kind(item: dict[str, Any]) -> str | None:
        if item["stage"] == "done" or item["archived"]:
            return None
        if item["recurring"]:
            return "recurring"
        if item["fire_and_forget"]:
            return "fire_and_forget"
        return "started_by_sweeper" if item["id"] in started else None

    return [
        *({"kind": kind, "session_id": session.session_id, "item_id": None, "name": name_of(kind, session), "logo": logo_of(kind)}
          for kind, session in sorted(rows, key=lambda row: place[row[0]])),
        *({"kind": kind, "item_id": item["id"], "session_id": item["sessions"][0] if item["sessions"] else None}
          for item in items if (kind := task_kind(item))),
    ]


def session_starts(conn: sqlite3.Connection, session_ids: set[str]) -> dict[str, dict[str, Any]]:
    """The message each session started with, by session id: its author, the name it gave the session, its item
    and when it was written. A session started outside Cockpit has none."""
    marks = ",".join("?" * len(session_ids))
    return {
        start["session_id"]: start
        for start in db.rows(conn.execute(
            "SELECT session_id, author, new_name, item_id, created_at FROM messages WHERE id IN"
            f" (SELECT MIN(id) FROM messages WHERE new_cwd IS NOT NULL AND session_id IN ({marks}) GROUP BY session_id)",
            sorted(session_ids),
        ).fetchall())
    }


def session_tasks(conn: sqlite3.Connection, session_ids: set[str]) -> dict[str, int]:
    """The item each session works on now, by session id: of the items that list the session, the one whose message
    reached it last. A message still waiting, taken back or failed has not reached it. A session no item lists has
    none."""
    marks = ",".join("?" * len(session_ids))
    return dict(conn.execute(
        "SELECT sent.session_id, sent.item_id FROM"
        " (SELECT session_id, item_id, MAX(sent_at) AS last, MAX(id) AS newest FROM messages"
        f" WHERE state = 'sent' AND item_id IS NOT NULL AND session_id IN ({marks}) GROUP BY session_id, item_id) sent"
        " JOIN items ON items.id = sent.item_id"
        " WHERE EXISTS (SELECT 1 FROM json_each(items.sessions) WHERE value = sent.session_id)"
        " ORDER BY sent.last, sent.newest",
        sorted(session_ids),
    ).fetchall())


def shown_session_names(conn: sqlite3.Connection, sessions: list[Session]) -> dict[str, str]:
    """Each session's name as the page and `cockpit get` show it, by session id (SPEC SESSION-3, SESSION-26): a
    session Cockpit started on an item, still under the name Cockpit gave it, goes by the title of the item it works
    on now, cut as at the start. That is the item whose message reached it last among the items that list it, and the item
    it started on while none lists it. A to-do's session starts under the user's whole first words, the title the
    to-do has then, and `claude agents` keeps that name; once an agent gives the item its short title, the session
    shows that. A session renamed since keeps its own name. Only for showing: checks such as which session is the
    sweep go by `Session.name`."""
    names = {session.session_id: session.name for session in sessions}
    starts = {
        session_id: start for session_id, start in session_starts(conn, set(names)).items()
        if start["new_name"] and start["new_name"] == names[session_id]
    } if sessions else {}
    tasks = session_tasks(conn, set(starts)) if starts else {}
    for session_id, start in starts.items():
        tasks.setdefault(session_id, start["item_id"])
    item_ids = sorted({item_id for item_id in tasks.values() if item_id is not None})
    titles = dict(conn.execute(
        f"SELECT id, title FROM items WHERE id IN ({','.join('?' * len(item_ids))})", item_ids
    ).fetchall()) if item_ids else {}

    for session_id in starts:
        if title := titles.get(tasks[session_id]):
            names[session_id] = title[:NEW_SESSION_NAME_CHARS]
    return names


def archive_states(conn: sqlite3.Connection, alive: set[str]) -> dict[str, dict[str, Any]]:
    """Each session's latest archive that still holds, by session id. `state` is archiving (Cockpit's
    message waits, or the session's turn on it runs), archived (stopped; Sessions leaves it out) or failed
    (with why). A session running again after its archive is back."""
    states: dict[str, dict[str, Any]] = {}
    for archive in db.rows(
        conn.execute(
            "SELECT * FROM session_archives WHERE cancelled_at IS NULL AND revived_at IS NULL ORDER BY id"
        ).fetchall()
    ):
        if archive["failure"]:
            state = "failed"
        elif archive["stopped_at"]:
            state = "archived"
        else:
            state = "archiving"
        states[archive["session_id"]] = {
            "state": state, "step_id": archive["step_id"], "failure": archive["failure"],
        }
    return {
        session_id: entry for session_id, entry in states.items()
        if not (entry["state"] == "archived" and session_id in alive)
    }


def recent_archives(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """The user's archives of the last ARCHIVE_CHECK_HOURS, newest first, for the sweep to check that each makes
    sense (SPEC SESSION-4)."""
    return db.rows(
        conn.execute(
            "SELECT a.*, s.ask AS step_ask, s.item_id FROM session_archives a JOIN steps s ON s.id = a.step_id"
            " WHERE a.asked_at >= ? ORDER BY a.id DESC",
            (_iso(now - timedelta(hours=ARCHIVE_CHECK_HOURS)),),
        ).fetchall()
    )


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    run = db.row(conn.execute("SELECT * FROM command_runs WHERE id = ?", (run_id,)).fetchone())
    if run is None:
        raise NotFound(f"no command run {run_id}")
    return run


def latest_runs(conn: sqlite3.Connection, step_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The newest command run of each of these steps, by step id."""
    marks = ",".join("?" * len(step_ids))
    return {
        run["step_id"]: run
        for run in db.rows(
            conn.execute(
                "SELECT * FROM command_runs WHERE id IN"
                f" (SELECT MAX(id) FROM command_runs WHERE step_id IN ({marks}) GROUP BY step_id)",
                step_ids,
            ).fetchall()
        )
    }


# The user's own changes to a goal: the last one is when the goal last changed (`changed_at`).
GOAL_CHANGES = ("goal.added", "goal.edited", "goal.moved", "goal.paused", "goal.resumed")


def goal_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The user's goals that are not dropped, most important first (`position` 1, 2, ...), paused ones in their place.

    `changed_at` is when the user last added, reworded, moved, paused or resumed the goal: the inbox can weigh
    recently changed priorities more, and the creation time alone hid a reword (SPEC RANK-20)."""
    marks = ", ".join("?" * len(GOAL_CHANGES))
    return db.rows(
        conn.execute(
            "SELECT id, text, position, created_at, paused_at, coalesce((SELECT max(at) FROM events"
            f" WHERE kind IN ({marks}) AND json_extract(data, '$.goal_id') = goals.id), created_at) AS changed_at"
            " FROM goals WHERE dropped_at IS NULL ORDER BY position, id",
            GOAL_CHANGES,
        ).fetchall()
    )


def get_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    goal = db.row(conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone())
    if goal is None:
        raise NotFound(f"goal {goal_id} does not exist")
    return goal


def _held_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    goal = get_goal(conn, goal_id)
    if goal["dropped_at"]:
        raise Conflict(f"goal {goal_id} was dropped at {goal['dropped_at']}")
    return goal


def _goal_order(conn: sqlite3.Connection, without: int) -> list[int]:
    """The ids of the goals that are not dropped, in order, less `without`."""
    return [
        record["id"]
        for record in conn.execute(
            "SELECT id FROM goals WHERE dropped_at IS NULL AND id != ? ORDER BY position, id", (without,)
        ).fetchall()
    ]


def _number_goals(conn: sqlite3.Connection, ids: list[int]) -> None:
    conn.executemany("UPDATE goals SET position = ? WHERE id = ?", list(enumerate(ids, start=1)))


def _put_goal_at(conn: sqlite3.Connection, goal_id: int, position: int) -> None:
    """Place the goal at `position` among the goals that are not dropped (past the end: last), and number them."""
    ids = _goal_order(conn, goal_id)
    ids.insert(min(position, len(ids) + 1) - 1, goal_id)
    _number_goals(conn, ids)


def add_goal(conn: sqlite3.Connection, text: str) -> dict[str, Any]:
    """The user adds a goal at the top of the list. It holds until the user pauses or drops it, and wakes the sweeper."""
    if not text.strip():
        raise Invalid("the goal is empty")
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO goals (text, position, created_at) VALUES (?, 0, ?)", (text.strip(), db.now_iso())
        )
        goal_id: int = cursor.lastrowid  # ty: ignore[invalid-assignment]
        _put_goal_at(conn, goal_id, 1)
        patterns.record(conn, "goal.added", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def set_goals(conn: sqlite3.Connection, entries: list[tuple[int | None, str, bool]]) -> list[dict[str, Any]]:
    """The user writes the whole list at once, most important first (UI-65): each entry the goal it is (its id, or None
    for a new one), its text, and whether it is paused.

    An entry with the id of a current goal is that goal: it keeps its items wherever it moves, takes the entry's words
    and pause. An entry without one (written in this browser before the editor sent ids, or naming a goal that is
    gone) is the first unclaimed goal with the same text, or else a new goal. The goals left over are dropped. Each
    change is recorded as its own goal event, so the sweeper reads it.
    """
    wanted = [(goal_id, text.strip(), paused) for goal_id, text, paused in entries if text.strip()]
    with db.transaction(conn):
        current = goal_list(conn)
        by_id = {goal["id"]: goal for goal in current}
        kept: list[dict[str, Any] | None] = [None] * len(wanted)
        unused = list(current)
        for index, (goal_id, _, _) in enumerate(wanted):
            same = by_id.get(goal_id)
            if same is not None and same in unused:
                kept[index] = same
                unused.remove(same)
        for index, (_, text, _) in enumerate(wanted):
            same = next((goal for goal in unused if goal["text"] == text), None)
            if kept[index] is None and same is not None:
                kept[index] = same
                unused.remove(same)
        for goal in unused:
            conn.execute("UPDATE goals SET dropped_at = ? WHERE id = ?", (db.now_iso(), goal["id"]))
            patterns.record(conn, "goal.dropped", "user", None, None, None, {"goal_id": goal["id"]})
        ids: list[int] = []
        for index, (_, text, paused) in enumerate(wanted):
            goal = kept[index]
            if goal is None:
                cursor = conn.execute(
                    "INSERT INTO goals (text, position, created_at, paused_at) VALUES (?, 0, ?, ?)",
                    (text, db.now_iso(), db.now_iso() if paused else None),
                )
                added: int = cursor.lastrowid  # ty: ignore[invalid-assignment]
                patterns.record(conn, "goal.added", "user", None, None, None, {"goal_id": added, "place": index + 1})
                if paused:
                    patterns.record(conn, "goal.paused", "user", None, None, None, {"goal_id": added})
                ids.append(added)
                continue
            if goal["text"] != text:
                conn.execute("UPDATE goals SET text = ? WHERE id = ?", (text, goal["id"]))
                patterns.record(conn, "goal.edited", "user", None, None, None, {"goal_id": goal["id"]})
            if goal["position"] != index + 1:
                patterns.record(
                    conn, "goal.moved", "user", None, None, None,
                    {"goal_id": goal["id"], "from": goal["position"], "to": index + 1},
                )
            if paused and goal["paused_at"] is None:
                conn.execute("UPDATE goals SET paused_at = ? WHERE id = ?", (db.now_iso(), goal["id"]))
                patterns.record(conn, "goal.paused", "user", None, None, None, {"goal_id": goal["id"]})
            if not paused and goal["paused_at"] is not None:
                conn.execute("UPDATE goals SET paused_at = NULL WHERE id = ?", (goal["id"],))
                patterns.record(conn, "goal.resumed", "user", None, None, None, {"goal_id": goal["id"]})
            ids.append(goal["id"])
        _number_goals(conn, ids)
        return goal_list(conn)


def reword_goal(conn: sqlite3.Connection, goal_id: int, text: str) -> dict[str, Any]:
    """The user rewords a goal; it keeps its place, its items and its pause."""
    if not text.strip():
        raise Invalid("the goal is empty")
    with db.transaction(conn):
        goal = _held_goal(conn, goal_id)
        if goal["text"] == text.strip():
            return goal
        conn.execute("UPDATE goals SET text = ? WHERE id = ?", (text.strip(), goal_id))
        patterns.record(conn, "goal.edited", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def move_goal(conn: sqlite3.Connection, goal_id: int, position: int) -> dict[str, Any]:
    """The user moves a goal to `position` (1 is the top; past the end, the bottom); the others close up around it."""
    with db.transaction(conn):
        goal = _held_goal(conn, goal_id)
        _put_goal_at(conn, goal_id, position)
        moved = get_goal(conn, goal_id)
        if moved["position"] != goal["position"]:
            patterns.record(
                conn, "goal.moved", "user", None, None, None,
                {"goal_id": goal_id, "from": goal["position"], "to": moved["position"]},
            )
        return moved


def pause_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    """The user sets a goal aside: it keeps its place, and the sweeper and the ranking leave it out until the user resumes it."""
    with db.transaction(conn):
        goal = _held_goal(conn, goal_id)
        if goal["paused_at"]:
            raise Conflict(f"goal {goal_id} was already paused at {goal['paused_at']}")
        conn.execute("UPDATE goals SET paused_at = ? WHERE id = ?", (db.now_iso(), goal_id))
        patterns.record(conn, "goal.paused", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def resume_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    with db.transaction(conn):
        goal = _held_goal(conn, goal_id)
        if goal["paused_at"] is None:
            raise Conflict(f"goal {goal_id} is not paused")
        conn.execute("UPDATE goals SET paused_at = NULL WHERE id = ?", (goal_id,))
        patterns.record(conn, "goal.resumed", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def drop_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    """The user takes back a goal that no longer holds. It keeps its last position, for the Undo."""
    with db.transaction(conn):
        _held_goal(conn, goal_id)
        conn.execute("UPDATE goals SET dropped_at = ? WHERE id = ?", (db.now_iso(), goal_id))
        _number_goals(conn, _goal_order(conn, goal_id))
        patterns.record(conn, "goal.dropped", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def restore_goal(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    """The user undoes a drop: the goal holds again in its old place, with its id, items and pause."""
    with db.transaction(conn):
        goal = get_goal(conn, goal_id)
        if goal["dropped_at"] is None:
            raise Conflict(f"goal {goal_id} was not dropped")
        conn.execute("UPDATE goals SET dropped_at = NULL WHERE id = ?", (goal_id,))
        _put_goal_at(conn, goal_id, goal["position"])
        patterns.record(conn, "goal.restored", "user", None, None, None, {"goal_id": goal_id})
        return get_goal(conn, goal_id)


def project_checkout(conn: sqlite3.Connection, project: str | None) -> str | None:
    """The project's own checkout (SPEC SESSION-24), or None when it has none or there is no project."""
    if project is None:
        return None
    found = conn.execute("SELECT checkout FROM projects WHERE name = ?", (project,)).fetchone()
    return found[0] if found is not None else None


def checkouts(conn: sqlite3.Connection, checkouts_dir: Path) -> list[str]:
    """Where a new session may start: the checkouts directory itself first, then each git checkout in it and each
    project's own checkout, which may sit deeper in it (SPEC SESSION-24)."""
    found = set()
    for path in checkouts_dir.iterdir():
        try:
            if path.is_dir() and (path / ".git").exists():
                found.add(str(path))
        except OSError as exc:
            log.error("checking checkout %s failed: %s", path, exc)
    root = checkouts_dir.resolve()
    for name, checkout in conn.execute("SELECT name, checkout FROM projects WHERE checkout IS NOT NULL"):
        try:
            inside = Path(checkout).resolve().is_relative_to(root)
        except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop, on Python 3.12
            log.error("checking project %r's checkout %s failed: %s; its new sessions start elsewhere", name, checkout, exc)
            continue
        if not inside:
            log.error("project %r's checkout %s is outside %s; its new sessions start elsewhere", name, checkout, root)
        elif (Path(checkout) / ".git").exists():
            found.add(checkout)
        else:
            log.error("project %r's checkout %s is no git checkout any more; its new sessions start elsewhere", name, checkout)
    return [str(checkouts_dir)] + sorted(found)


START_OPTION_KEYS = ("model", "effort", "account", "speed")


def still_offered(conn: sqlite3.Connection, provider: str | None,
                  chosen: dict[str, str | None]) -> tuple[str | None, dict[str, str | None], list[str]]:
    """Picks kept from earlier (an item's from Add) with each one the setup no longer offers left to the default, as
    the page's startPicks does: all of them for an agent since turned off. Also returns the picks it dropped."""
    if provider is not None and provider not in config.setup().providers:
        return None, {key: None for key in START_OPTION_KEYS}, [f"agent {provider}"]
    runs = provider or config.setup().default_provider
    offered = config.SESSION_OPTIONS[runs]
    allowed = {
        "model": [name for name, _ in db.session_models(conn, runs)],
        "effort": config.session_efforts(runs, chosen.get("model") or offered["models"][0][0]),
        "account": [each.name for each in accounts.in_use(config.ACCOUNTS, [])] if runs == "claude" else [],
        "speed": [each["name"] for each in config.session_speeds(runs, chosen.get("model") or offered["models"][0][0])],
    }
    kept = {key: value if value is None or value in allowed[key] else None for key, value in chosen.items()}
    return provider, kept, [f"{key} {chosen[key]}" for key in START_OPTION_KEYS if chosen[key] != kept[key]]


def start_options(conn: sqlite3.Connection, provider: str | None,
                  chosen: dict[str, str | None]) -> tuple[str | None, dict[str, str | None] | None]:
    """The provider, model, effort, account and speed the user picked for a new session (SPEC SESSION-22), checked
    against what config.SESSION_OPTIONS (and for models, db.session_models) offers for that provider: None for a choice left to the default, and for
    the options when every one is. A Codex session runs on the one Codex login Cockpit's app server uses."""
    if provider is not None and provider not in config.setup().providers:
        raise Invalid(f"provider {provider} is not enabled")
    if not any(chosen.values()):
        return provider, None
    runs = provider or config.setup().default_provider
    offered = config.SESSION_OPTIONS[runs]
    model, effort, account, speed = (chosen.get(key) for key in START_OPTION_KEYS)
    if model is not None and model not in [name for name, _ in db.session_models(conn, runs)]:
        raise Invalid(f"{runs} offers no model {model}")
    if effort is not None and effort not in config.session_efforts(runs, model or offered["models"][0][0]):
        raise Invalid(f"{runs} model {model or offered['models'][0][0]} offers no effort {effort}")
    if account is not None:
        if runs != "claude":
            raise Invalid("only a Claude session picks its account")
        if account not in [each.name for each in config.ACCOUNTS]:
            raise Invalid(f"no Claude account {account}")
    try:
        config.validate_speed(runs, model or offered["models"][0][0], speed)
    except ValueError as exc:
        raise Invalid(str(exc)) from exc
    return provider, {"model": model, "effort": effort, "account": account, **({"speed": speed} if speed else {})}


def create_message(
    conn: sqlite3.Connection,
    author: str,
    text: str,
    target: dict[str, Any],
    checkouts_dir: Path,
) -> dict[str, Any]:
    """Record a queued message with a resolved target; delivery happens afterwards. A message the user wrote
    arrives as the user's own prompt (SPEC MSG-3, delivery.py)."""
    if not text.strip():
        raise Invalid("the message is empty")
    if author == "cockpit":
        # Cockpit's own words carry a title, the user's reason or a check's output: the action goes, and a line in
        # them that reads as a sender header is marked.
        text = defused(text)
    elif author != "user" and FORGED_HEADER.search(text):
        raise Invalid("a message from an agent may not contain a line like Cockpit's sender header ('Message from … via Cockpit' or 'Message from Cockpit itself')")
    item_id = target.get("item_id")
    if item_id is not None:
        # A page drawn before a merge still offers the side task (SPEC NEXT-55).
        item_id = joined_item(conn, item_id)
    step_id = target.get("step_id")
    session_id = target.get("session_id")
    new_cwd = target.get("new_cwd")
    # Fork (SPEC MSG-11): the new session starts from this session's conversation, in its folder (`new_cwd`) and on
    # its account and model.
    fork_of = target.get("fork_of")
    provider = target.get("provider")
    chosen = {key: target.get(key) for key in START_OPTION_KEYS}
    selected = provider is not None or any(chosen.values())
    if selected and fork_of is not None:
        raise Invalid("a fork keeps its source session's options")
    if selected and new_cwd is None and author != "user":
        raise Invalid("only the user chooses a session's next model and effort")
    if new_cwd is None and chosen["account"] is not None:
        raise Invalid("change an existing Claude account with Move to account")
    if fork_of is not None and new_cwd is None:
        raise Invalid("a fork starts in the folder of the session it forks")
    new_name = None
    step_ask = None
    step_version = None
    if step_id is not None:
        step = get_step(conn, step_id)
        if item_id is not None and item_id != step["item_id"]:
            raise Invalid(f"step {step_id} belongs to item {step['item_id']}, not item {item_id}")
        item_id = step["item_id"]
        step_ask = step["ask"]
        step_version = conn.execute("SELECT MAX(id) FROM step_versions WHERE step_id = ?", (step_id,)).fetchone()[0]
    # A to-do's first session starts with what the user picked on Add, unless the start names its own; once a
    # session starts on the item (delivery's _after_send clears them), later ones start at the defaults (SPEC SESSION-22).
    if new_cwd is not None and fork_of is None and item_id is not None and provider is None and not any(chosen.values()):
        kept = conn.execute("SELECT start_options FROM items WHERE id = ?", (item_id,)).fetchone()
        if kept is not None and kept[0] is not None:
            stored = json.loads(kept[0])
            provider, chosen, dropped = still_offered(conn, stored["provider"],
                                                      {key: stored.get(key) for key in START_OPTION_KEYS})
            if dropped:
                log.error("item %s's picks from Add no longer offered start at the defaults: %s", item_id, ", ".join(dropped))
    if session_id is None and new_cwd is None:
        if item_id is None:
            raise Invalid("pick where the message goes: an item, a session, or a new session")
        session_id = target_session(conn, item_id, step_id)
        if session_id is None:
            raise Invalid("this item has no linked session; pick a session or start a new one")
    if new_cwd is not None:
        if session_id is not None:
            raise Invalid("a message goes to one session or a new session, not both")
        if fork_of is None and new_cwd not in checkouts(conn, checkouts_dir):
            raise Invalid(f"{new_cwd} is not a checkout under {checkouts_dir}")
        title = get_item(conn, item_id)["title"] if item_id is not None else text.strip().splitlines()[0]
        new_name = title[:NEW_SESSION_NAME_CHARS]
    if item_id is not None:
        get_item(conn, item_id)
    if session_id is not None:
        from cockpit.handovers import destination

        session_id = destination(conn, session_id)
    if selected and new_cwd is None and provider is None:
        provider = "codex" if conn.execute("SELECT 1 FROM codex_threads WHERE session_id = ?", (session_id,)).fetchone() else "claude"
    provider, new_options = start_options(conn, provider, chosen)
    cursor = conn.execute(
        "INSERT INTO messages (author, item_id, step_id, step_ask, step_version, return_baseline, session_id,"
        " new_cwd, new_name, text, state, created_at, as_prompt, provider, new_options, fork_of)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)",
        (
            author, item_id, step_id, step_ask, step_version, step_version, session_id, new_cwd, new_name, text,
            db.now_iso(), author == "user", provider, json.dumps(new_options) if new_options is not None else None,
            fork_of,
        ),
    )
    if session_id is not None:
        _revive_archives(conn, session_id)
    return get_message(conn, cursor.lastrowid)  # ty: ignore[invalid-argument-type]


# How the model picker weighs the user's past picks (SPEC SESSION-22): a pick counts one point, halving every five
# days, so picks older than two months no longer count.
PICK_HALF_LIFE_DAYS = 5
PICK_WINDOW_DAYS = 60
MODEL_PICKER_KEY = "model_picker"


def model_pick_scores(conn: sqlite3.Connection, now: datetime) -> dict[str, float]:
    """Each model's weight from the sessions the user started on it and the replies that moved a session to it, keyed
    `provider/model`. A new session left at the defaults counts for the default model of the default provider."""
    setup = config.setup()
    scores: dict[str, float] = {}
    since = (now - timedelta(days=PICK_WINDOW_DAYS)).isoformat()
    # The WHERE clause matches messages_model_choice's word for word, as a partial index needs.
    for provider, model, created_at in conn.execute(
        "SELECT provider, json_extract(new_options, '$.model'), created_at FROM messages"
        " INDEXED BY messages_model_choice WHERE state = 'sent'"
        " AND (via = 'new' OR json_extract(new_options, '$.model') IS NOT NULL) AND session_id IS NOT NULL"
        " AND author = 'user' AND created_at >= ?",
        (since,),
    ):
        runs = provider or setup.default_provider
        if runs not in setup.providers:
            continue
        key = f"{runs}/{model or config.SESSION_OPTIONS[runs]['models'][0][0]}"
        age_days = (now - datetime.fromisoformat(created_at)).total_seconds() / 86400
        scores[key] = scores.get(key, 0.0) + 0.5 ** (age_days / PICK_HALF_LIFE_DAYS)
    return scores


def model_picker(conn: sqlite3.Connection) -> dict[str, Any]:
    """The user's starred models, each `provider/model`, and the one new sessions start on (SPEC SESSION-22)."""
    return db.kv_get(conn, MODEL_PICKER_KEY) or {"favorites": [], "default": None, "at": 0}


def set_model_picker(conn: sqlite3.Connection, favorites: list[str], default: str | None, at: int) -> dict[str, Any]:
    """Keep the stars the page sent, unless it already has a change made later (`at`, the page's clock in ms): pages
    resend unconfirmed changes, so an older one can arrive after a newer one. Only a newly starred model must be one
    Cockpit offers: a starred model it stopped offering stays starred until the user takes the star off."""
    with db.transaction(conn):
        stored = model_picker(conn)
        if at <= stored["at"]:
            return stored
        setup = config.setup()
        for each in set(favorites) - set(stored["favorites"]):
            provider, _, model = each.partition("/")
            if provider not in setup.providers or model not in [name for name, _ in db.session_models(conn, provider)]:
                raise Invalid(f"no model {each} to star")
        if len(set(favorites)) != len(favorites):
            raise Invalid("a model is starred twice")
        if default is not None and default not in favorites:
            raise Invalid("the default model must be starred")
        kept = {"favorites": favorites, "default": default, "at": at}
        db.kv_set(conn, MODEL_PICKER_KEY, kept)
        return kept


def chosen_models(conn: sqlite3.Connection, session_ids: list[str]) -> dict[str, spend.ModelChoices]:
    """The models deliberately chosen for each of `session_ids`, latest choice first (SPEC SESSION-20). Only delivered
    choices count; an unsent request has not changed the session. A new session's implicit choice is MAIN_MODEL.
    Asking only for the sessions needed matters: the page reads this on every refresh, and each row returned waits for
    the GIL while other threads compute."""
    chosen: dict[str, spend.ModelChoices] = {}
    # Without table statistics SQLite would pick messages_state, which narrows the read far less. The WHERE clause
    # matches messages_model_choice's word for word, as a partial index needs.
    for session_id, model, via in conn.execute(
        "SELECT session_id, COALESCE(json_extract(new_options, '$.model'), ?), via FROM messages"
        " INDEXED BY messages_model_choice WHERE state = 'sent'"
        " AND (via = 'new' OR json_extract(new_options, '$.model') IS NOT NULL)"
        " AND session_id IS NOT NULL AND session_id IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
        (config.MAIN_MODEL, json.dumps(session_ids)),
    ):
        selection = chosen.setdefault(session_id, spend.ModelChoices(models=[], launched=False))
        selection.launched |= via == "new"
        if model not in selection.models:
            selection.models.append(model)
    return chosen


def started_models(conn: sqlite3.Connection, session_ids: list[str]) -> dict[str, str]:
    """Each of `session_ids`' latest delivered model choice, or its launch model before any switch (SPEC SESSION-22)."""
    return {session_id: selection.models[0] for session_id, selection in chosen_models(conn, session_ids).items()}


def wrong_model_investigation(row: dict[str, Any], name: str) -> str:
    """The to-do Investigate on a wrong-model warning adds (SPEC SESSION-20): what the warning showed, with the
    session's id and the times in UTC, and the work its session does."""
    calls = "1 call" if row["calls"] == 1 else f"{row['calls']} calls"
    now_on = f"It is back on {row['intended']} now." if row["back"] else f"It is still on {row['model']}."

    def minute(stamp: str) -> str:
        return f"{stamp[:10]} {stamp[11:16]} UTC"

    return (
        f"Investigate why session “{name}” ran on {row['model']} instead of {row['intended']}\n\n"
        f"Cockpit's wrong-model warning: session {row['session_id']} made {calls} on {row['model']}, from"
        f" {minute(row['first'])} to {minute(row['last'])}. It should run on {row['intended']}. {now_on}\n\n"
        "Find what changed its model: read its transcript and Cockpit's record of how it started or resumed, and"
        " check whether a /model command, Claude Code itself, a resume or Cockpit's session start switched it. Fix"
        " the cause where it lies in our code or setup, and report what you found and what you changed."
    )


WRONG_MODELS_DISMISSED_KEY = "wrong_models_dismissed"


def dismiss_wrong_model(
    conn: sqlite3.Connection, session_id: str, model: str, rows: list[dict[str, Any]] | None, now: datetime
) -> None:
    """The user's close on a wrong-model banner (SPEC SESSION-20): it stays away while that session keeps answering on
    that model. `rows` are the wrong-model rows showing now (SpendIndex.wrong_models); a close whose session and model
    left them, as their last call there passed WRONG_MODEL_HOURS ago, is dropped, so a later change warns afresh.
    `rows` is None while the index is still reading the transcripts after a restart; every close is kept then."""
    with db.transaction(conn):
        kept = (db.kv_get(conn, WRONG_MODELS_DISMISSED_KEY) or {}).items()
        if rows is None:
            dismissed = dict(kept)
        else:
            live = {f"{row['session_id']} {row['model']}" for row in rows}
            dismissed = {key: close for key, close in kept if key in live}
        dismissed[f"{session_id} {model}"] = {"at": now.isoformat()}
        db.kv_set(conn, WRONG_MODELS_DISMISSED_KEY, dismissed)


def not_dismissed(conn: sqlite3.Connection, rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The wrong-model rows without those the user closed (dismiss_wrong_model). A close whose session and model left
    the rows, as their last call there passed WRONG_MODEL_HOURS ago, is dropped here, so that model warns afresh when
    the session uses it again. Every state read runs this (pages poll it, sweeps read it), so the drop lands within
    minutes of the row leaving. `rows` is None while the index is still reading the transcripts after a restart:
    nothing shows and every close is kept, as the rows to compare against are not counted yet."""
    if rows is None:
        return []
    live = {f"{row['session_id']} {row['model']}" for row in rows}
    dismissed = db.kv_get(conn, WRONG_MODELS_DISMISSED_KEY) or {}
    if any(key not in live for key in dismissed):
        with db.transaction(conn):
            dismissed = db.kv_get(conn, WRONG_MODELS_DISMISSED_KEY) or {}
            dismissed = {key: close for key, close in dismissed.items() if key in live}
            db.kv_set(conn, WRONG_MODELS_DISMISSED_KEY, dismissed)
    return [row for row in rows if f"{row['session_id']} {row['model']}" not in dismissed]


WARNINGS_SNOOZED_KEY = "warnings_snoozed"


def snooze_warning(conn: sqlite3.Connection, key: str, until: str | None, now: datetime) -> None:
    """The user's snooze on a warning in Inbox (SPEC UI-72), by the warning's key ("claude:personal", "claude:work"):
    it stays out of Inbox until `until`, on every page; None wakes it. Snoozes already over are dropped."""
    with db.transaction(conn):
        kept = db.kv_get(conn, WARNINGS_SNOOZED_KEY) or {}
        snoozed = {name: end for name, end in kept.items() if datetime.fromisoformat(end) > now and name != key}
        if until is not None:
            snoozed[key] = until
        db.kv_set(conn, WARNINGS_SNOOZED_KEY, snoozed)


def snoozed_warnings(conn: sqlite3.Connection, now: datetime) -> dict[str, str]:
    """The warnings snoozed now (snooze_warning): each key with the time it comes back."""
    kept = db.kv_get(conn, WARNINGS_SNOOZED_KEY) or {}
    return {key: until for key, until in kept.items() if datetime.fromisoformat(until) > now}


SNOOZE_READS_KEY = "snooze_reads"
# How long the page hears how a typed snooze time was read.
SNOOZE_READ_KEPT = timedelta(days=1)


def start_snooze_read(conn: sqlite3.Connection, target: str, words: str, until: str, now: datetime) -> str:
    """The user snoozed `target` ("step:12", or "warning:" and a warning's key) in their own words (SPEC VIEW-29): it
    sleeps until the stand-in time `until` while Claude reads the words (settle_snooze_read). A later snooze of the
    same target replaces this read. The read's id."""
    read_id = secrets.token_hex(8)
    with db.transaction(conn):
        reads = snooze_reads(conn, now)
        reads[target] = {
            "id": read_id, "words": words, "status": "reading", "until": until, "reason": "", "at": _iso(now),
        }
        db.kv_set(conn, SNOOZE_READS_KEY, reads)
    return read_id


def settle_snooze_read(
    conn: sqlite3.Connection, target: str, read_id: str, until: str | None, reason: str, now: datetime
) -> None:
    """How Claude read the words of the snooze read `read_id` (start_snooze_read): the target sleeps until `until`
    instead of its stand-in time, or with None it wakes, and the page says `reason`. When the user acted on the target
    since, by a new snooze, a wake or a close, nothing changes but that the read is forgotten, so the target shows no
    read that will never end. A step closed since, still at the stand-in time, takes the time read, so an Undo of the
    close brings it back as the words asked."""
    with db.transaction(conn):
        reads = db.kv_get(conn, SNOOZE_READS_KEY) or {}
        entry = reads.get(target)
        if entry is None or entry.get("id") != read_id:
            return
        stand_in = entry["until"]

        def forget() -> None:
            reads.pop(target)
            db.kv_set(conn, SNOOZE_READS_KEY, reads)

        kind, _, name = target.partition(":")
        if kind == "step":
            step_id = int(name)
            still = conn.execute(
                "SELECT status FROM steps WHERE id = ? AND snoozed_until = ?", (step_id, stand_in)
            ).fetchone()
            if still is None:
                forget()
                return
            if until is None and still["status"] == "open":
                step_action(conn, step_id, "snooze", {"until": None}, "user")
            else:
                conn.execute("UPDATE steps SET snoozed_until = ? WHERE id = ?", (until, step_id))
        else:
            if snoozed_warnings(conn, now).get(name) != stand_in:
                forget()
                return
            snooze_warning(conn, name, until, now)
        if until is None:
            reads[target] = entry | {"status": "unread", "reason": reason}
        else:
            reads[target] = entry | {"status": "read", "until": until}
        db.kv_set(conn, SNOOZE_READS_KEY, reads)


def snooze_reads(conn: sqlite3.Connection, now: datetime) -> dict[str, dict[str, str]]:
    """The typed snooze times of the last day, by target (start_snooze_read): the words, `status` ("reading", "read"
    or "unread"), the time it sleeps until and, when unread, the reason."""
    reads = db.kv_get(conn, SNOOZE_READS_KEY) or {}
    return {target: entry for target, entry in reads.items()
            if datetime.fromisoformat(entry["at"]) > now - SNOOZE_READ_KEPT}


SNOOZE_READ_CUT = "Cockpit restarted before it read the time"


def interrupt_snooze_reads(conn: sqlite3.Connection, now: datetime) -> int:
    """At startup: the reads a restart cut off, which no process will finish, end unread, so each target wakes with
    SNOOZE_READ_CUT on its card in place of waking at the stand-in time while its row still says Reading. The number
    of reads ended."""
    cut = [(target, entry["id"]) for target, entry in snooze_reads(conn, now).items() if entry["status"] == "reading"]
    for target, read_id in cut:
        settle_snooze_read(conn, target, read_id, None, SNOOZE_READ_CUT, now)
    return len(cut)


def forget_snooze_read(conn: sqlite3.Connection, target: str, now: datetime) -> None:
    """The user acted on `target` again: how its words were read no longer applies. Reads past SNOOZE_READ_KEPT go
    too."""
    with db.transaction(conn):
        reads = snooze_reads(conn, now)
        reads.pop(target, None)
        db.kv_set(conn, SNOOZE_READS_KEY, reads)


WARNINGS_HANDED_KEY = "warnings_handed"


def hand_warning(conn: sqlite3.Connection, key: str, item_id: int) -> None:
    """The user's message on a warning (SPEC UI-82) hands the warning, by its key, to the to-do the message made: it
    stays out of Inbox until that to-do ships or closes (handed_warnings). Hand-offs whose to-do closed are dropped."""
    with db.transaction(conn):
        handed = handed_warnings(conn)
        db.kv_set(conn, WARNINGS_HANDED_KEY, handed | {key: item_id})


def unhand_warning(conn: sqlite3.Connection, key: str) -> None:
    """Gives the warning handed under `key` (hand_warning) back to Inbox."""
    with db.transaction(conn):
        handed: dict[str, int] = db.kv_get(conn, WARNINGS_HANDED_KEY)
        del handed[key]
        db.kv_set(conn, WARNINGS_HANDED_KEY, handed)


def handed_warnings(conn: sqlite3.Connection) -> dict[str, int]:
    """The warnings handed to a to-do that is still open (hand_warning), each key with that to-do's id. A to-do merged
    into another hands its warnings on to the item it joined. A warning whose to-do shipped (prod), is done or is
    archived is left out, so it comes back to Inbox while its cause still holds: a shipped to-do can wait days on the
    user's finish step, and the warning must not stay away that long."""
    handed: dict[str, int] = db.kv_get(conn, WARNINGS_HANDED_KEY) or {}
    open_ids: dict[str, int] = {}
    # One item per query, not the whole table: every page poll runs this, and each row read waits for the GIL.
    for key, item_id in handed.items():
        row = conn.execute("SELECT id, stage, archived, merged_into FROM items WHERE id = ?", (item_id,)).fetchone()
        while row["merged_into"] is not None:
            row = conn.execute(
                "SELECT id, stage, archived, merged_into FROM items WHERE id = ?", (row["merged_into"],)
            ).fetchone()
        if row["stage"] not in ("prod", "done") and not row["archived"]:
            open_ids[key] = row["id"]
    return open_ids


def chosen_effort(conn: sqlite3.Connection, session_id: str) -> str | None:
    """The effort the user picked when `session_id` started (SPEC SESSION-22), or None for the default."""
    found = conn.execute(
        "SELECT json_extract(new_options, '$.effort') FROM messages WHERE state = 'sent' AND session_id = ?"
        " AND json_extract(new_options, '$.effort') IS NOT NULL ORDER BY id DESC LIMIT 1", (session_id,)
    ).fetchone()
    return found[0] if found else None


def mark_sender(conn: sqlite3.Connection, message_id: int, session_id: str) -> dict[str, Any]:
    """Record the session an agent's message comes from (SPEC MSG-12), so its receiver can reply there."""
    conn.execute("UPDATE messages SET from_session = ? WHERE id = ?", (session_id, message_id))
    return get_message(conn, message_id)


def _revive_archives(conn: sqlite3.Connection, session_id: str) -> None:
    """A message to an archived session brings it back (SPEC SESSION-4): Cockpit leaves it running and shows
    it in Sessions again. Cockpit's archive message, when it still waits, is set aside unsent; the user's own
    closing words that the archive waited on still go."""
    now = db.now_iso()
    for archive in db.rows(
        conn.execute(
            "SELECT a.* FROM session_archives a WHERE a.session_id = ? AND a.revived_at IS NULL"
            " AND a.cancelled_at IS NULL AND a.failure = ''",
            (session_id,),
        ).fetchall()
    ):
        conn.execute("UPDATE session_archives SET revived_at = ? WHERE id = ?", (now, archive["id"]))
        if archive["message_id"] is not None:
            conn.execute(
                "UPDATE messages SET state = 'failed', detail = ?, dismissed_at = ?, dismissed_by = 'cockpit',"
                " dismiss_reason = ? WHERE id = ? AND state = 'queued' AND author = 'cockpit'",
                (
                    "Not sent: a later message to the session brought it back first.", now,
                    "a later message to the session brought it back before this one went out", archive["message_id"],
                ),
            )


def _message_items(conn: sqlite3.Connection, message: dict[str, Any]) -> set[int]:
    """The items a message's attachments may be on: its own item, or for a message to a session, an item that
    session works on."""
    if message["item_id"] is not None:
        return {message["item_id"]}
    return {
        row[0] for row in conn.execute(
            "SELECT i.id FROM items i, json_each(i.sessions) s WHERE s.value = ?", (message["session_id"],)
        )
    }


def attach_message_images(conn: sqlite3.Connection, message: dict[str, Any], image_ids: list[int]) -> dict[str, Any]:
    """The images the user sends with a message (SPEC MSG-18), inside the caller's transaction. The page puts each on
    the message's task first: the message's own item, or for a message to a session, an item that session works on.
    The delivered text names them (delivery.compose). Returns the message as stored."""
    if not image_ids:
        return message
    if len(image_ids) > ITEM_IMAGES_MAX:
        raise Invalid(f"a message carries at most {ITEM_IMAGES_MAX} images")
    allowed = _message_items(conn, message)
    for image_id in image_ids:
        image = _image_info(conn, image_id)
        if image["item_id"] not in allowed:
            raise Invalid(f"image {image_id} is on item {image['item_id']}, not on this message's task")
    conn.execute("UPDATE messages SET images = ? WHERE id = ?", (json.dumps(image_ids), message["id"]))
    return get_message(conn, message["id"])


def attach_message_files(conn: sqlite3.Connection, message: dict[str, Any], file_ids: list[int]) -> dict[str, Any]:
    """The files of any kind the user sends with a message (SPEC MSG-18), as `attach_message_images` takes images:
    each on the message's task, inside the caller's transaction. The delivered text says where each is on disk
    (delivery.compose). Returns the message as stored."""
    if not file_ids:
        return message
    if len(file_ids) > MESSAGE_FILES_MAX:
        raise Invalid(f"a message carries at most {MESSAGE_FILES_MAX} files")
    allowed = _message_items(conn, message)
    for file_id in file_ids:
        found = _file_info(conn, file_id)
        if found["item_id"] not in allowed:
            raise Invalid(f"file {file_id} is on item {found['item_id']}, not on this message's task")
    conn.execute("UPDATE messages SET files = ? WHERE id = ?", (json.dumps(file_ids), message["id"]))
    return get_message(conn, message["id"])


def message_files(conn: sqlite3.Connection, message: dict[str, Any]) -> list[dict[str, Any]]:
    """The metadata of the files a message carries, in the order the user attached them."""
    return [_file_info(conn, file_id) for file_id in message["files"]]


def get_message(conn: sqlite3.Connection, message_id: int) -> dict[str, Any]:
    message = db.row(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())
    if message is None:
        raise NotFound(f"message {message_id} does not exist")
    return message


def retry_message(conn: sqlite3.Connection, message_id: int, actor: str) -> dict[str, Any]:
    """Queue an unchanged failed message again, preserving its author and saved choices.

    Record who retried it. A dismissed message stays dismissed.
    """
    message = get_message(conn, message_id)
    pending_handover = conn.execute(
        "SELECT 1 FROM session_handovers WHERE message_id = ? AND target_session_id IS NULL", (message_id,),
    ).fetchone()
    if pending_handover is not None and message["handover_context"] is None and message["provider"] != "claude":
        raise Conflict("Use Hand to Codex again so Cockpit can check and stop the Claude session before retrying.")
    with db.transaction(conn):
        updated = conn.execute(
            "UPDATE messages SET state = 'queued', detail = '', waits_since = NULL, capacity_since = NULL"
            " WHERE id = ? AND state = 'failed' AND dismissed_at IS NULL",
            (message_id,),
        )
        if updated.rowcount == 0:
            message = get_message(conn, message_id)
            if message["dismissed_at"] is not None:
                raise Conflict(
                    f"message {message_id} was dismissed by {message['dismissed_by']}; a dismissed message is not retried"
                )
            raise Conflict(f"message {message_id} is {message['state']}; only failed messages can be retried")
        if actor == "user":
            conn.execute("UPDATE messages SET quota_recovery_stop = NULL WHERE id = ?", (message_id,))
        reopened = _retry_reopens(conn, message, actor) and reopen_for_message(conn, message["item_id"])
        patterns.record(
            conn, "message.retried", actor, message["item_id"], message["step_id"], None,
            {"message_id": message_id},
        )
    return get_message(conn, message_id) | {"reopened": reopened}


def from_ask(conn: sqlite3.Connection, message_id: int) -> bool:
    """The message takes an Ask's question and answer to the session (SPEC MSG-11)."""
    return conn.execute("SELECT 1 FROM side_chats WHERE sent_message_id = ?", (message_id,)).fetchone() is not None


def _retry_reopens(conn: sqlite3.Connection, message: dict[str, Any], actor: str) -> bool:
    """The user sends their own words again, which take up a finished task as they would the first time (SPEC
    CONTROL-28). The closing answer or last message of the finish that holds is part of that finish, and an Ask's
    answer handed on is no new words."""
    if actor != "user" or message["author"] != "user" or message["item_id"] is None or from_ask(conn, message["id"]):
        return False
    finish = get_finish(conn, message["item_id"])
    return finish is None or finish["message_id"] != message["id"]


def dismiss_message(conn: sqlite3.Connection, message_id: int, reason: str | None, actor: str) -> dict[str, Any]:
    """Set a message aside: a failed one whose work was done another way or is no longer needed, or one that
    waits for its session's turn (SPEC MSG-3) or for a place among the working sessions (SPEC SESSION-23) whose text
    reached the session another way (SPEC MSG-5).

    The user may leave out the reason; an agent gives one line. A waiting message
    becomes `failed` with "Not sent". Either records who dismissed it, when and
    why; the failure counts and lists leave it out from then on, and a retry of
    it is refused.
    """
    reason = reason.strip() if reason is not None else None
    if actor != "user" and not reason:
        raise Invalid("an agent says why it dismisses a message, e.g. 'the item has a working session since 10:00'")
    if reason is not None and "\n" in reason:
        raise Invalid("the reason is one line")
    with db.transaction(conn):
        updated = conn.execute(
            "UPDATE messages SET dismissed_at = ?, dismissed_by = ?, dismiss_reason = ?, state = 'failed',"
            " detail = CASE WHEN state != 'queued' THEN detail WHEN capacity_since IS NOT NULL THEN ? ELSE ? END"
            " WHERE id = ? AND dismissed_at IS NULL"
            " AND (state = 'failed' OR (state = 'queued' AND (waits_since IS NOT NULL OR capacity_since IS NOT NULL)))",
            (db.now_iso(), actor, reason or None, "Not sent: set aside while it waited for a free place.",
             "Not sent: set aside while it waited for the session's turn.", message_id),
        )
        message = get_message(conn, message_id)
        if updated.rowcount == 0:
            if message["dismissed_at"] is not None:
                raise Conflict(f"message {message_id} was already dismissed by {message['dismissed_by']}")
            raise Conflict(
                f"message {message_id} is {message['state']}. Only a failed message, or one that waits for its"
                " session's turn or for a place, can be dismissed."
            )
        patterns.record(
            conn, "message.dismissed", actor, message["item_id"], message["step_id"], None,
            {"message_id": message_id, "reason": message["dismiss_reason"]},
        )
    return message


# Delivery that Cockpit could not confirm (delivery.uncertain) begins its detail with this (SPEC MSG-5).
UNCERTAIN = "Delivery uncertain"
# How long after its last delivery attempt Cockpit keeps looking on its own for an uncertain message in its
# session's transcript (confirm_uncertain); a resumed session shows it within minutes. A close of the step it
# handed over looks once more, however old it is (confirm_delivery).
CONFIRM_WINDOW = timedelta(hours=1)


def confirm_delivery(conn: sqlite3.Connection, message: dict[str, Any]) -> bool:
    """Whether the message reached its session: it was sent, or it failed as uncertain and its session's transcript
    shows it arrived. Such a message is then recorded as sent, set aside or not, so its step can close (SPEC MSG-5)."""
    if message["state"] == "sent":
        return True
    if message["state"] != "failed" or not message["detail"].startswith(UNCERTAIN) or message["session_id"] is None:
        return False
    at = received(message["session_id"], prefixed(message["author"], message["text"]), message["created_at"])
    if at is None:
        return False
    with db.transaction(conn):
        # Only the failure read above: another caller may have confirmed it, or a Retry queued it, meanwhile.
        if conn.execute(
            "UPDATE messages SET state = 'sent', sent_at = ?, detail = ?, dismissed_at = NULL, dismissed_by = NULL,"
            " dismiss_reason = NULL WHERE id = ? AND state = 'failed' AND detail = ?",
            (at, f"Confirmed later: the session's transcript shows it arrived at {at}.", message["id"], message["detail"]),
        ).rowcount == 0:
            return get_message(conn, message["id"])["state"] == "sent"
        patterns.record(
            conn, "message.sent", message["author"], message["item_id"], message["step_id"], None,
            {"message_id": message["id"], "via": message["via"], "confirmed": True},
        )
        if message["author"] == "user" and message["item_id"] is not None:
            conn.execute("UPDATE items SET touched_at = ? WHERE id = ?", (db.now_iso(), message["item_id"]))
    log.info("message %s to session %s was delivered after all, at %s", message["id"], message["session_id"], at)
    return True


def confirming(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """The uncertain messages whose delivery failed within CONFIRM_WINDOW, by their last `message.failed` event,
    so a retry of an old message gets its own hour."""
    return db.rows(conn.execute(
        "SELECT * FROM messages WHERE state = 'failed' AND detail LIKE ? AND session_id IS NOT NULL AND id IN"
        " (SELECT json_extract(data, '$.message_id') FROM events WHERE kind = 'message.failed' AND at >= ?)",
        (UNCERTAIN + "%", (now - CONFIRM_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")),
    ).fetchall())


def confirm_uncertain(conn: sqlite3.Connection, now: datetime) -> None:
    """Record as sent each uncertain message still `confirming` that its session's transcript shows."""
    for message in confirming(conn, now):
        confirm_delivery(conn, message)


def failure_sentence(message: dict[str, Any], session_names: dict[str, str]) -> str:
    """One plain sentence for the user on what failed: the message's target and the reason delivery recorded."""
    if message["new_cwd"] is not None:
        subject, failed, happened = f"The new session in {Path(message['new_cwd']).name}", "could not start", "started"
    else:
        session_id = message["session_id"] or ""
        name = session_names.get(session_id) or f"session {session_id[:8]}"
        subject, failed, happened = f"The message to {name}", "was not delivered", "arrived"
    detail = message["detail"].strip()
    if detail.startswith("Delivery uncertain"):
        return f"{subject}: Cockpit could not tell whether it {happened}; check the session before retrying"
    return f"{subject} {failed}: {failure_reason(detail)}"


def behind_dialog(message: dict[str, Any], dialogs: dict[str, datetime]) -> bool:
    """The message reached a live session's queue after a dialog opened in its terminal, and the dialog is
    still open: the session reads it once the dialog is answered. `dialogs`: session UUID to when its
    open dialog came."""
    opened = dialogs.get(message["session_id"] or "")
    sent = rank.parse_time(message["sent_at"])
    return opened is not None and message["state"] == "sent" and sent is not None and sent >= opened


def open_dialogs(sessions: list[Session]) -> dict[str, datetime]:
    """Session UUID to when the dialog it waits at in its terminal came. A session's job file changes state
    when its dialog opens, so its last change is when the dialog came."""
    return {
        session.session_id: opened
        for session in sessions
        if session.waits_on_dialog and (opened := rank.parse_time(session.updated_at)) is not None
    }


def restart_text(session: Session) -> str:
    """What the user's Restart on a session at a dialog Cockpit cannot answer tells it (SPEC PERM-8): to make the
    call again, which brings the request to the user."""
    opened = open_dialogs([session]).get(session.session_id)
    if opened is None:
        raise Conflict("the session no longer waits at a dialog in its terminal")
    asked = f' ("{session.needs}")' if session.needs else ""
    return (
        f"{user_name()} restarted this session from Cockpit. A dialog in your terminal{asked} had waited since"
        f" {opened:%H:%M} UTC, and Cockpit cannot answer a dialog there. If you still need that call, make it"
        f" again. Its permission request now comes to {user_name()} on Cockpit."
    )


def restart_message(conn: sqlite3.Connection, session: Session, checkouts_dir: Path, text: str) -> dict[str, Any]:
    """Queue the message that resumes a session Cockpit restarts from a dialog in its terminal (SPEC PERM-8),
    `text` first. It repeats the messages that reached its queue behind the dialog: the stopped process may
    never have read them."""
    opened = open_dialogs([session]).get(session.session_id)
    if opened is None:
        raise Conflict("the session no longer waits at a dialog in its terminal")
    held = [
        message
        for message in db.rows(
            conn.execute(
                "SELECT * FROM messages WHERE session_id = ? AND state = 'sent' ORDER BY id", (session.session_id,)
            )
        )
        if behind_dialog(message, {session.session_id: opened})
    ]
    if held:
        text += "\n\nThese messages reached your queue while the dialog was open, so you may not have read them:"
        for message in held:
            sender = {"user": user_name(), "cockpit": "Cockpit"}.get(message["author"], message["author"].replace(":", " "))
            text += f"\n\n{rank.parse_time(message['sent_at']):%H:%M} UTC, from {sender}:\n{message['text']}"
    return create_message(conn, "cockpit", text, {"session_id": session.session_id}, checkouts_dir)


def target_session(conn: sqlite3.Connection, item_id: int, step_id: int | None) -> str | None:
    """The step's own target if it names one, else the item's first (primary) session."""
    if step_id is not None:
        step = get_step(conn, step_id)
        if step["item_id"] != item_id:
            raise Invalid(f"step {step_id} belongs to item {step['item_id']}, not item {item_id}")
        if step["session_id"]:
            return step["session_id"]
    sessions = get_item(conn, item_id)["sessions"]
    return sessions[0] if sessions else None


def check_seen_target(step_id: int, session_id: str | None, seen: str | None) -> None:
    """Refuse a press on Run, Allow or a finish key when the step's session (`target_session`) is no longer the
    one the user's page showed (`seen`, None for no session), so the press reaches the session shown."""
    if session_id != seen:
        raise Conflict(f"step {step_id} goes to another session since your page showed it; read it again")


def add_feedback(
    conn: sqlite3.Connection, text: str, step_id: int | None, item_id: int | None, target: str, quote: str,
    detail: str, seconds: int,
) -> dict[str, Any]:
    if not text.strip():
        raise Invalid("the feedback is empty")
    if target and not target.startswith(FEEDBACK_TARGET_PREFIXES):
        raise Invalid(f"a feedback target starts with {' or '.join(FEEDBACK_TARGET_PREFIXES)}")
    need = None
    if step_id is not None:
        step = get_step(conn, step_id)
        item_id, need = step["item_id"], step["need"]
    elif item_id is not None:
        get_item(conn, item_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO feedback (step_id, item_id, text, target, quote, detail, seconds, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (step_id, item_id, text, target, quote, detail, seconds, db.now_iso()),
        )
        patterns.record(
            conn, "feedback.added", "user", item_id, step_id, need, {"feedback_id": cursor.lastrowid, "target": target}
        )
    return db.row(conn.execute("SELECT * FROM feedback WHERE id = ?", (cursor.lastrowid,)).fetchone())  # ty: ignore[invalid-return-type]


def doc_comments(conn: sqlite3.Connection, prefix: str, since: str) -> list[dict[str, Any]]:
    """The user's comments on targets starting with `prefix`: all unread ones, and read ones from `since` on."""
    return db.rows(
        conn.execute(
            "SELECT id, target, quote, detail, text, created_at, read_at FROM feedback"
            " WHERE substr(target, 1, length(?)) = ? AND (read_at IS NULL OR created_at >= ?) ORDER BY created_at",
            (prefix, prefix, since),
        ).fetchall()
    )


def feedback_list(conn: sqlite3.Connection, unread_only: bool) -> list[dict[str, Any]]:
    where = "WHERE f.read_at IS NULL" if unread_only else ""
    return db.rows(
        conn.execute(
            "SELECT f.*, s.ask AS step_ask, i.title AS item_title FROM feedback f"
            " LEFT JOIN steps s ON s.id = f.step_id LEFT JOIN items i ON i.id = f.item_id"
            f" {where} ORDER BY f.created_at"
        ).fetchall()
    )


def mark_feedback_read(conn: sqlite3.Connection, ids: list[int]) -> None:
    conn.executemany("UPDATE feedback SET read_at = ? WHERE id = ? AND read_at IS NULL", [(db.now_iso(), i) for i in ids])


# Good writing examples (SPEC FEEDBACK-8): what the user marked as well written on Cockpit. A step keeps its
# Markdown and a shared page its HTML, as they were when marked; a part of a tab keeps the words the user saw.
WRITING_KINDS = ("step", "page", "part")
# good: writing to reproduce; bad: writing the user found hard to understand, to avoid (SPEC FEEDBACK-8).
WRITING_VERDICTS = ("good", "bad")


def _step_markdown(step: dict[str, Any]) -> str:
    parts = [f"# {step['ask']}", step["why"], step["body"]]
    parts += [f"## {detail['title']}\n\n{detail['body']}" for detail in step["details"]]
    if step["draft"]:
        parts.append(f"## Draft\n\n{step['draft']}")
    if step["core_links"]:
        parts.append("## Core links\n\n" + "\n".join(f"- [{link['label']}]({link['url']})" for link in step["core_links"]))
    if step["closes"]:
        parts.append("## Close these tasks\n\n" + "\n".join(f"- Item {entry['item_id']}: {entry['why']}" for entry in step["closes"]))
    if step["reply_hint"]:
        parts.append(f"## Reply hint\n\n{step['reply_hint']}")
    return "\n\n".join(part for part in parts if part)


def _tab_title(target: str) -> str:
    """The tab a part was on, from its target: `page:/usage/spend/td` is on the Usage page."""
    tab = re.match(r"page:/([a-z]+)", target)
    return f"{tab[1].capitalize()} page" if tab else "Cockpit page"


def add_writing_example(
    conn: sqlite3.Connection, verdict: str, kind: str, target: str, quote: str, note: str, step_id: int | None,
    item_id: int | None, page_id: int | None, session_id: str | None, sessions: list[Session],
) -> dict[str, Any]:
    """Keep a copy of what the user marked as good or as hard to understand (`verdict`), with who wrote it and the
    skills that session had loaded when it wrote it (`sessions.skills_loaded`). `session_id`: the session the picked
    part names (a message in a step's history), else null and the step's or item's session counts as the writer.
    A whole step marked again on the same text replaces the earlier mark: one verdict per step text."""
    if verdict not in WRITING_VERDICTS:
        raise Invalid(f"a writing example's verdict is one of {', '.join(WRITING_VERDICTS)}")
    if kind not in WRITING_KINDS:
        raise Invalid(f"a writing example's kind is one of {', '.join(WRITING_KINDS)}")
    written_by = ""
    # When it was written, for the skills loaded by then: a page's last change or a step's last text, else (a message
    # the part names, or words on a tab) now, which counts any skill loaded since too.
    written_at = db.now_iso()
    step_version_id = None
    if kind == "page":
        if page_id is None:
            raise Invalid("a page example names its page")
        page = item_page(conn, page_id)
        title, text, fmt, item_id, written_by = page["title"], page["html"], "html", page["item_id"], page["added_by"]
        target = target or f"page:/pages/{page_id}"
        written_at = page["updated_at"]
    elif step_id is not None:
        item_id = get_step(conn, step_id)["item_id"]
        # The step's last text is its newest `step_versions` row (a put of only the score, size or progress adds
        # none): its words, writer and time come from that one row, so a put meanwhile cannot pair one text with
        # another's writer.
        text_version = db.row(conn.execute(
            "SELECT * FROM step_versions WHERE step_id = ? ORDER BY id DESC LIMIT 1", (step_id,)
        ).fetchone())
        assert text_version is not None, f"step {step_id} has no text version"
        if kind == "step" or session_id is None:
            written_by, written_at = text_version["actor"], text_version["at"]
        session_id = session_id or target_session(conn, item_id, step_id)
        if kind == "step":
            title, text, fmt, target = text_version["ask"], _step_markdown(text_version), "markdown", f"step:{step_id}"
            step_version_id = text_version["id"]
        else:
            title, text, fmt = text_version["ask"], quote, "text"
    elif kind == "step":
        raise Invalid("a step example names its step")
    else:
        title, text, fmt = (get_item(conn, item_id)["title"] if item_id is not None else _tab_title(target)), quote, "text"
    if item_id is not None and session_id is None:
        sessions_of_item = get_item(conn, item_id)["sessions"]
        session_id = sessions_of_item[0] if sessions_of_item else None
    if not text.strip():
        raise Invalid("the marked part has no text")
    session_name = shown_session_names(conn, sessions).get(session_id, "") if session_id else ""
    # Read before the transaction: a long transcript takes seconds.
    skills = skills_loaded(session_id, written_at) if session_id else []
    with db.transaction(conn):
        if step_version_id is not None:
            conn.execute(
                "DELETE FROM writing_examples WHERE kind = 'step' AND step_id = ? AND step_version_id = ?",
                (step_id, step_version_id),
            )
        cursor = conn.execute(
            "INSERT INTO writing_examples (verdict, kind, title, target, text, format, note, step_id, item_id, page_id,"
            " session_id, session_name, written_by, skills, step_version_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (verdict, kind, title, target, text, fmt, note.strip(), step_id, item_id, page_id, session_id, session_name,
             written_by, json.dumps(skills), step_version_id, db.now_iso()),
        )
        patterns.record(
            conn, "writing.marked", "user", item_id, step_id, None,
            {"example_id": cursor.lastrowid, "kind": kind, "verdict": verdict},
        )
    return writing_example(conn, cursor.lastrowid)  # ty: ignore[invalid-argument-type]


def _writing_out(example: dict[str, Any]) -> dict[str, Any]:
    """A step's Markdown also rendered, for the page; a page's HTML and a part's words show as they are."""
    return example | {"text_html": markdown_html(example["text"], NO_REFS) if example["format"] == "markdown" else ""}


def writing_example(conn: sqlite3.Connection, example_id: int) -> dict[str, Any]:
    example = db.row(
        conn.execute(
            "SELECT w.*, i.title AS item_title FROM writing_examples w LEFT JOIN items i ON i.id = w.item_id"
            " WHERE w.id = ?",
            (example_id,),
        ).fetchone()
    )
    if example is None:
        raise NotFound(f"writing example {example_id} does not exist")
    return _writing_out(example)


def writing_examples(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every example, newest first."""
    rows = db.rows(
        conn.execute(
            "SELECT w.*, i.title AS item_title FROM writing_examples w LEFT JOIN items i ON i.id = w.item_id"
            " ORDER BY w.created_at DESC, w.id DESC"
        ).fetchall()
    )
    return [_writing_out(row) for row in rows]


def remove_writing_example(conn: sqlite3.Connection, example_id: int) -> dict[str, Any]:
    example = writing_example(conn, example_id)
    conn.execute("DELETE FROM writing_examples WHERE id = ?", (example_id,))
    return example


def clear_step_writing(conn: sqlite3.Connection, step_id: int) -> dict[str, Any]:
    """Clear the verdict the step's current text holds: the user pressed its pressed key on the card again. A mark on an earlier text of the step stays; with none on this text, nothing changes."""
    step = get_step(conn, step_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM writing_examples WHERE kind = 'step' AND step_id = ?"
            " AND step_version_id = (SELECT MAX(v.id) FROM step_versions v WHERE v.step_id = ?)",
            (step_id, step_id),
        )
        patterns.record(conn, "writing.cleared", "user", step["item_id"], step_id, None, {"removed": cursor.rowcount})
    return {"removed": cursor.rowcount}


def sweep_last_active(conn: sqlite3.Connection, sweep: dict[str, Any]) -> datetime:
    """The latest write by the sweep's agent since it started: its heartbeat. Its events count, which a later
    edit by someone else does not overwrite and which a step check (no `updated_at`) also writes; the delivery
    worker's records of its messages do not, as a restart marks a dead sweep's messages failed."""
    by = sweep["by"]
    latest = conn.execute(
        "SELECT MAX(at) FROM ("
        " SELECT MAX(at) AS at FROM events WHERE at >= ? AND actor = ? AND kind NOT IN ('message.sent', 'message.failed')"
        " UNION ALL SELECT MAX(updated_at) FROM items WHERE updated_by = ?"
        " UNION ALL SELECT MAX(updated_at) FROM steps WHERE updated_by = ?"
        " UNION ALL SELECT MAX(created_at) FROM messages WHERE author = ?)",
        (sweep["started_at"], by, by, by, by),
    ).fetchone()[0]
    started = rank.parse_time(sweep["started_at"])
    written = rank.parse_time(latest)
    return max(started, written) if written else started  # ty: ignore[invalid-argument-type, invalid-return-type]


def sweep_running(conn: sqlite3.Connection, now: datetime) -> dict[str, Any] | None:
    sweep = db.kv_get(conn, "last_sweep")
    if sweep is None or sweep.get("finished_at"):
        return None
    if now - sweep_last_active(conn, sweep) > timedelta(minutes=SWEEP_SILENT_MINUTES):
        return None
    return sweep


def stopped_sweep_warnings(conn: sqlite3.Connection, sweep: dict[str, Any], now: datetime) -> list[str]:
    """The page's warning about `sweep`, which stopped without finishing, when Cockpit's restart of it did not help:
    the restart started no new sweep within CHECK_IN_MINUTES, or `sweep` started after the restart of an earlier
    sweep and no sweep has finished since, so it gets no restart of its own (`sweeper.wake_due`). No warning while the
    restart has not been sent or has time left."""
    recovery = db.kv_get(conn, "sweep_recovery")
    if recovery is None:
        return []
    started, last = rank.parse_time(sweep["started_at"]), sweep_last_active(conn, sweep)
    stopped = f"The sweep that started at {started:%H:%M} UTC last wrote at {last:%H:%M} UTC and stopped without finishing"
    if recovery["stopped"] != sweep["id"]:
        return [
            f"{stopped}. An earlier sweep stopped the same way and Cockpit restarted it once, so Cockpit sent no"
            " second restart."
        ]
    restarted = rank.parse_time(recovery["at"])
    if now - restarted <= timedelta(minutes=CHECK_IN_MINUTES):  # ty: ignore[unsupported-operator]
        return []
    return [f"{stopped}, and the restart Cockpit sent at {restarted:%H:%M} UTC has started no new sweep."]


def unassigned_closing_answers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Closing answers with no agent, still in effect, that no sweep has recorded as handled."""
    return db.rows(conn.execute(
        "SELECT e.id, e.item_id, e.step_id, i.title, s.ask, json_extract(e.data, '$.answer') AS answer"
        " FROM events e JOIN item_finishes f ON f.id = json_extract(e.data, '$.finish_id')"
        " JOIN items i ON i.id = e.item_id JOIN steps s ON s.id = e.step_id"
        " WHERE e.kind = 'sweep.closing_answer' AND f.reopened_at IS NULL AND i.stage = 'done' AND i.archived = 0"
        " AND NOT EXISTS (SELECT 1 FROM events h WHERE h.step_id = e.step_id AND h.kind = 'sweep.closing_answer_handled'"
        " AND json_extract(h.data, '$.answer_id') = e.id) ORDER BY e.id"
    ).fetchall())


def handle_closing_answer(conn: sqlite3.Connection, answer_id: int, actor: str) -> None:
    """The sweep gave this closing answer's work an owner, or found it asks for none, so no later sweep gets it.
    Recorded per answer and at once: a sweep that fails or stops afterwards leaves it handled."""
    with db.transaction(conn):
        answer = conn.execute(
            "SELECT item_id, step_id, need FROM events WHERE id = ? AND kind = 'sweep.closing_answer'", (answer_id,)
        ).fetchone()
        if answer is None:
            raise NotFound(f"there is no closing answer {answer_id}")
        patterns.record(conn, "sweep.closing_answer_handled", actor, answer["item_id"], answer["step_id"],
                        answer["need"], {"answer_id": answer_id})


def start_sweep(conn: sqlite3.Connection, actor: str, reorder: bool) -> dict[str, Any]:
    with db.transaction(conn):
        running = sweep_running(conn, datetime.now(UTC))
        if running is not None:
            raise Conflict(f"a sweep started at {running['started_at']} by {running['by']} is still running")
        sweep = {
            "id": uuid.uuid4().hex[:12],
            "by": actor,
            "started_at": db.now_iso(),
            "finished_at": None,
            "summary": "",
            "error": "",
            "reorder": reorder,
        }
        closing_answers = [] if reorder else unassigned_closing_answers(conn)
        db.kv_set(conn, "last_sweep", sweep)
        # The sweep reads the whole state now, so earlier changes no longer call for a wake-up. A reorder (SPEC SWEEP-25)
        # reads only what it scores, so they still do.
        if not reorder:
            db.kv_set(conn, "sweep_seen_event", conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
        patterns.record(conn, "sweep.started", actor, None, None, None, {"sweep_id": sweep["id"]})
    return sweep | {"closing_answers": closing_answers}


def finish_sweep(conn: sqlite3.Connection, sweep_id: str, summary: str, error: str, actor: str) -> dict[str, Any]:
    """Record the sweep's end. `warning` is set when a light sweep or fill, not a reorder, finished while a full one was due (SPEC
    SCOPE-3)."""
    warning = ""
    if not error and patterns.sweep_kind(summary) not in ("full", "reorder") and patterns.full_sweep_due(conn, datetime.now(UTC)):
        warning = (
            f"no full sweep finished in the last {patterns.FULL_SWEEP_HOURS} hours. Run one next, and read every"
            " configured source for new work, and report any source you could not read."
        )
    with db.transaction(conn):
        sweep = db.kv_get(conn, "last_sweep")
        if sweep is None or sweep["id"] != sweep_id:
            raise Conflict(f"sweep {sweep_id} is not the latest sweep; a newer one replaced it")
        if sweep["finished_at"]:
            raise Conflict(f"sweep {sweep_id} already finished")
        sweep |= {"finished_at": db.now_iso(), "summary": summary, "error": error}
        db.kv_set(conn, "last_sweep", sweep)
        db.kv_set(conn, "sweep_recovery", None)  # a finished sweep leaves no stopped one to restart
        _stronger_first(conn, datetime.now(UTC), None)  # the sweep's scores, all in (`_swap_places`)
        patterns.record(
            conn, "sweep.finished", actor, None, None, None, {"sweep_id": sweep_id, "summary": summary, "error": error}
        )
    return sweep | {"warning": warning}


# The work in progress the sweeper picks for the sidebar (SPEC VIEW-17): the few pieces of work that matter most
# among those waiting on someone other than the user, each with one short line on what it waits for.
IN_PROGRESS_MAX = 5
IN_PROGRESS_LINE_MAX = 90


def put_in_progress(conn: sqlite3.Connection, actor: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace the list; each entry is {"item_id", "line"}, on an open item, at most once."""
    if len(entries) > IN_PROGRESS_MAX:
        raise Invalid(f"{len(entries)} entries; at most {IN_PROGRESS_MAX}")
    kept: list[dict[str, Any]] = []
    for entry in entries:
        line = entry["line"].strip()
        if line.splitlines() != [line] or len(line) > IN_PROGRESS_LINE_MAX:
            raise Invalid(f"item {entry['item_id']}'s line must be one line of 1 to {IN_PROGRESS_LINE_MAX} characters")
        item = get_item(conn, entry["item_id"])
        if item["archived"] or item["stage"] == "done":
            raise Invalid(f"item {item['id']} is {'archived' if item['archived'] else 'done'}; the list holds work in progress")
        if any(other["item_id"] == item["id"] for other in kept):
            raise Invalid(f"item {item['id']} is listed twice")
        kept.append({"item_id": item["id"], "line": line})
    with db.transaction(conn):
        db.kv_set(conn, "in_progress", {"entries": kept, "by": actor, "at": db.now_iso()})
    return kept


# Who holds the ball on an item, first match wins: who the work waits for (SPEC VIEW-2). "you" is derived from
# the user's open, unsnoozed steps, whether in the user's queue or ready next for a place; a step the user handed
# to an agent gives the ball to agents. "merge" is work waiting for a release or a merge to its next stage (dev to
# staging, staging to prod). Work before dev with nothing to wait for is agent work, planning among it: the agents' while
# the item has a session. "nobody" is work no one is moving, such as work in prod with nothing waiting: the sweep's
# to fix.
BALLS = ("you", "people", "bots", "merge", "agents", "nobody", "done")
_WAITING_BALL = {"agent": "agents", "bot": "bots", "person": "people"}


# SQL for "the step `s` asks the user to act", the opposite of `is_read`.
ASKS = "s.need NOT LIKE 'read:%'"


def is_read(step: dict[str, Any]) -> bool:
    """A step that brings the user a result to read (need `read:…`, VIEW-16): it tells, and asks nothing the work
    waits for."""
    return step["need"].startswith("read:")


def ball_holder(
    item: dict[str, Any], asking_items: set[int], reading_items: set[int], working_items: set[int], handed_items: set[int],
    messaged_items: set[int],
) -> str:
    """Who the item's work waits for (SPEC VIEW-2). An open, unsnoozed step that asks the user to act puts it with the
    user. A read step leaves the work with whoever does it, and with the user, who has the result left to read, once
    nothing else holds it: no session working on it, nothing in `waiting_on`. An item in `messaged_items`, with the
    user's message on its way to a session that may not exist yet, is the agents' as well."""
    if item["id"] in asking_items:
        return "you"
    if item["id"] in handed_items:
        return "agents"
    if item["stage"] == "done":
        return "done"
    kinds = {entry["kind"] for entry in item["waiting_on"]}
    for kind in ("agent", "bot", "person"):
        if kind in kinds:
            return _WAITING_BALL[kind]
    if "release" in kinds or item["stage"] in ("dev", "staging"):
        return "merge"
    reading = item["id"] in reading_items
    if reading:
        return "agents" if item["id"] in working_items else "you"
    if item["stage"] in (None, "planning", "building", "review") and (item["sessions"] or item["id"] in messaged_items):
        return "agents"
    return "nobody"


# A session sent the user's message shows as working a moment later; until then its last change can be days old. A
# message still on its way after MESSAGE_GOES_WITHIN is stuck, and its session's stall shows again.
MESSAGE_STARTS_WITHIN = timedelta(minutes=1)
MESSAGE_GOES_WITHIN = timedelta(minutes=5)


def messaged_item_ids(conn: sqlite3.Connection, now: datetime) -> set[int]:
    """The items with a message from the user on its way to a session, written or with its item changed just now (a
    retried message keeps its old time, and its reopening changes the item), or sent to one in the last moment. The
    agents have that work from Send on, so the item shows in Busy (SPEC CONTROL-28), not as idle until the session
    starts."""
    goes_since = _iso(now - MESSAGE_GOES_WITHIN)
    # `+` and INDEXED BY keep SQLite from reading every message the user ever wrote.
    return {row[0] for row in conn.execute(
        "SELECT m.item_id FROM messages m JOIN items i ON i.id = m.item_id"
        " WHERE +m.author = 'user' AND m.state IN ('queued', 'sending') AND (m.created_at >= ? OR i.updated_at >= ?)"
        " UNION SELECT item_id FROM messages INDEXED BY messages_user_sent"
        " WHERE author = 'user' AND state = 'sent' AND sent_at >= ? AND item_id IS NOT NULL",
        (goes_since, goes_since, _iso(now - MESSAGE_STARTS_WITHIN)),
    )}


def messaged_session_since(conn: sqlite3.Connection, session_id: str, since: str) -> bool:
    """A message is on its way to the session or reached it at or after `since`: delivering one resumes a stopped
    session, so a listing taken before then may show it stopped while it runs."""
    return conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? AND (state = 'sending' OR (state = 'sent' AND sent_at >= ?))"
        " LIMIT 1",
        (session_id, since),
    ).fetchone() is not None


# Agent work on an item has stalled once every session on it has sat this long with nothing under way (SPEC SWEEP-20).
STALL_AFTER = timedelta(minutes=30)


def working(session: Session | None) -> bool:
    """The session works on its item: it is alive and its turn is not over (a turn, a background command, a
    scheduled prompt, a dialog). The sweeper works for every item, so it counts for none."""
    return session is not None and session.alive and not session.turn_over and session.name not in SWEEP_SESSION_NAMES


def stalled_since(
    item: dict[str, Any], step_sessions: list[str], snoozed: bool, messaged: bool, by_id: dict[str, Session], now: datetime
) -> str | None:
    """When the agents' work on `item` stopped: the last change of its sessions (the item's own, the agents it waits
    on and those its open steps name), once none of them has had a turn under way, a background command, subagent
    or scheduled prompt, or a dialog waiting in its terminal for STALL_AFTER. An agent it waits on `until` a time
    rests until then, also with its session stopped (a handover days away needs no running session), and the work
    stalls STALL_AFTER after it, which wakes the sweeper for urgent and high work (sweeper.note_stalls). None for an item whose next move is not the agents', one with a step the user snoozed (theirs to come
    back to), while the user's message is on its way to a session (`messaged`, `messaged_items`), while one of its
    sessions works, and while Cockpit does not list one of the item's or its steps'
    sessions (an interactive session, which has no job file, may be working, as `page_state`'s working_items
    counts it)."""
    if item["archived"] or item["ball"] != "agents" or snoozed or messaged:
        return None
    if any(session_id not in by_id for session_id in item["sessions"] + step_sessions):
        return None
    agents = [entry for entry in item["waiting_on"] if entry["kind"] == "agent"]
    ids = item["sessions"] + [entry["who"] for entry in agents] + step_sessions
    known = [
        by_id[session_id] for session_id in dict.fromkeys(ids)
        if session_id in by_id and by_id[session_id].name not in SWEEP_SESSION_NAMES
    ]
    if not known or any(working(session) for session in known):
        return None
    changes = [rank.parse_time(session.updated_at) for session in known] + [
        rank.parse_time(entry["until"]) for entry in agents
        if entry.get("until")
    ]
    last = max((change for change in changes if change is not None), default=None)
    return _iso(last) if last is not None and now - last >= STALL_AFTER else None


# The groups below the user's queue (SPEC VIEW-27, VIEW-33). Busy holds work running now or a message on its way.
# Waiting holds idle agents, future work and snoozed steps. Later holds low-priority work that would be stuck: the sweep
# takes it up only once the queue is short, so in Waiting it would bury the stuck work that needs a move.
# "you" and "done" are as `ball_holder` has them.
GROUPS = ("you", "busy", "waiting", "later", "done")
# Each row's hover line says in a few words what the agent works on or what the item waits for. `tip_at`, when set, is
# the time the page adds to it in the user's own time zone.
TIP_CHARS = 48
# The parts of Waiting, by what the work waits for, in the order the page shows them (SPEC VIEW-33): stuck work first,
# which nothing moves and which left the user no step (no one has the next move, or its agent stopped over an hour
# ago), then an agent blocked on approval, a limit or an error, then work on others' move (a person, a bot), then
# releases nearest prod first, then agents that resume at a set time, then agents whose turn is over while a command
# they left running in the background goes on. The page adds the user's own snoozed steps after these, with the rests
# the user chose (`by_user`, wait "snoozed").
WAIT_KINDS = ("stuck", "blocked", "person", "bot", "staging", "dev", "release", "resumes", "command")
# The kinds of background work (Session.in_flight) that keep a session's process alive with no model turn under way:
# a timer, an artifact watch, and a command or Monitor, which can run for days (a server, a script polling for a key).
WAITING_KINDS = ("session_cron", "artifact_watch", "local_bash", "monitor_mcp", "monitor_ws")
COMMAND_KINDS = ("local_bash", "monitor_mcp", "monitor_ws")
# An agent's `doing`: what it works on now, which Busy's hover line shows (SPEC VIEW-27).
DOING_CHARS = 60
AGENT_NAME_CHARS = 32
# Why an agent's work rests until its `until`, which Waiting's hover line says.
WHY_CHARS = 60
# Each background command an agent waits on, in Waiting's hover line.
WAIT_COMMAND_CHARS = 80


def _short(text: str, chars: int) -> str:
    """`text` on one line, its Markdown links and marks as plain words, cut to `chars` with an ellipsis."""
    text = " ".join(re.sub(r"[*`]", "", re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)).split())
    return text if len(text) <= chars else text[: chars - 1].rstrip() + "…"


def work_group(
    item: dict[str, Any], handed_asks: dict[int, str], names: dict[str, str], active: bool, blocked: str,
    waiting: tuple[str, list[dict[str, str]]] | None, now: datetime, snoozed_until: str | None, messaged: bool,
) -> dict[str, Any]:
    """The item's group on the page and its hover line (SPEC VIEW-27): {group, wait, tip, tip_at, why, command}. Busy's line is the
    agent's goal: the ask of the step the user handed it, else the `doing` the agent put, else where the item stands.
    Waiting's names what the item waits for: "review: Alex", "review-bot", "on staging", the agent and when it picks up,
    or the agent that stopped and when. `wait` sorts a Waiting item into its part of Waiting by what it waits for
    (WAIT_KINDS, or "snoozed" for a rest the user chose; None outside Waiting), and `why` says why a resting agent's
    work picks up only then. `names` holds the listed sessions' names by id; `active` says one of the
    item's sessions works now, which keeps it Busy whatever another agent's `until`. `waiting` (waiting_commands) is
    set when an agent's turn is over and only a command it left running goes on: Waiting's `command` then names each
    command with how long it has run. A `snoozed_until` keeps idle
    work in the user's snoozes; `messaged` keeps work Busy while its message reaches an agent. `item["stalled_since"]` and
    `item["ball"]` are already set."""
    ball = item["ball"]
    if ball in ("you", "done"):
        return {"group": ball, "wait": None, "tip": "", "tip_at": None, "why": "", "command": ""}
    # Low-priority work no one moves goes to Later, out of Waiting; a step the user snoozed keeps it in Waiting,
    # where the sidebar shows it under their snoozes.
    stuck = (
        {"group": "later", "wait": None} if item["priority"] == "low" and not snoozed_until
        else {"group": "waiting", "wait": "stuck"}
    )

    def agent(who: str) -> str:
        # A name too long to show whole is most often the opening words of a prompt, which read as a task, not a name.
        name = " ".join(names.get(who, "" if _looks_like_id(who) else who).split())
        if not name or len(name) > AGENT_NAME_CHARS or name.casefold() == item["title"].casefold():
            return "its agent"
        return f"agent “{name}”"

    if ball == "agents":
        if snoozed_until and not active and not messaged:
            return {"group": "waiting", "wait": "snoozed", "tip": "Snoozed until",
                    "tip_at": snoozed_until, "why": "", "command": ""}
        if blocked and not active and not messaged:
            return {"group": "waiting", "wait": "blocked", "tip": blocked, "tip_at": None, "why": "", "command": ""}
        later = sorted(
            ((rank.parse_time(entry["until"]), entry) for entry in item["waiting_on"]
             if entry["kind"] == "agent" and entry.get("until")),
            key=lambda pair: pair[0],
        )
        agents = [entry["who"] for entry in item["waiting_on"] if entry["kind"] == "agent"] + item["sessions"]
        if not active and not messaged and later and all(at > now for at, entry in later):  # ty: ignore[unsupported-operator]
            resumes, entry = later[0]
            return {"group": "waiting", "wait": "snoozed" if entry.get("by_user") else "resumes",
                    "tip": f"{agent(entry['who'])} resumes", "tip_at": _iso(resumes), "why": entry.get("why") or "", "command": ""}  # ty: ignore[invalid-argument-type]  # Entries with no until were filtered out above.
        if not active and not messaged and waiting is not None:
            waiter, commands = waiting
            # The agent of the oldest command, which the first line names.
            who = agent(commands[0]["who"] if commands else waiter)
            command = "\n".join(
                f"{one_line(entry['command'], WAIT_COMMAND_CHARS)}, started"
                f" {rank.age_words((now - datetime.fromisoformat(entry['started_at'])).total_seconds())}"
                for entry in commands
            )
            return {"group": "waiting", "wait": "command", "tip": f"{who} waits on a background command",
                    "tip_at": None, "why": "", "command": command}
        if not active and not messaged:
            who = agent(agents[0]) if agents else "its agent"
            return {**stuck,
                    "tip": f"{who} stopped" if item["stalled_since"] else f"{who} is idle",
                    "tip_at": item["stalled_since"], "why": "", "command": ""}
        goal = _short(handed_asks.get(item["id"]) or item["doing"] or item["agent_summary"] or item["summary"], TIP_CHARS)
        # A to-do's summary is often its title's own words, which the hover already shows above the line.
        same = goal.rstrip("…").casefold().startswith(_short(item["title"], 24).rstrip("…").casefold())
        return {"group": "busy", "wait": None, "tip": "" if same else goal, "tip_at": None, "why": "", "command": ""}
    if ball in ("people", "bots"):
        entry = next(entry for entry in item["waiting_on"] if entry["kind"] == ("person" if ball == "people" else "bot"))
        who = _short(entry["who"], 32)
        return {"group": "waiting", "wait": "person" if ball == "people" else "bot",
                "tip": f"{entry['what']}: {who}" if entry.get("what") else who, "tip_at": None, "why": "", "command": ""}
    if ball == "merge":
        release = next((entry["who"] for entry in item["waiting_on"] if entry["kind"] == "release"), "release")
        tip = f"on {item['stage']}" if item["stage"] in ("dev", "staging") else _short(release, TIP_CHARS)
        wait = {"dev": "dev", "staging": "staging"}.get(item["stage"], "release")
        return {"group": "waiting", "wait": wait, "tip": tip, "tip_at": None, "why": "", "command": ""}
    return {**stuck, "tip": "no next move", "tip_at": None, "why": "", "command": ""}


def rate_limited(session: Session) -> bool:
    """The provider limit ended this session's turn, even if a background command remains alive."""
    words = f"{session.needs} {session.detail}".lower()
    return session.state in ("blocked", "stopped") and any(
        word in words for word in ("429", "rate limit", "rate_limit", "usage limit")
    )


def moving(session: Session) -> bool:
    """A model at work now: a turn under way, or a subagent or workflow it started. A timer, an artifact watch or a
    command left running in the background (WAITING_KINDS) only keeps the process alive (SPEC VIEW-27)."""
    resting = session.in_flight and all(kind in WAITING_KINDS for kind in session.in_flight)
    return working(session) and not session.waits_on_dialog and not rate_limited(session) and (
        session.working_now or not resting
    )


def waits_on_command(session: Session) -> bool:
    """The agent's turn is over and only a background command or Monitor it started goes on (COMMAND_KINDS)."""
    return (
        working(session) and not session.working_now and not session.waits_on_dialog and not rate_limited(session)
        and any(kind in COMMAND_KINDS for kind in session.in_flight)
    )


def waiting_commands(related: list[Session]) -> tuple[str, list[dict[str, str]]] | None:
    """When an agent's turn is over and only a background command goes on (waits_on_command): the first such session's
    id, with the commands the item's agents wait on, oldest first, each as {command, started_at, who} with `who` its
    session's id. The list is empty when Cockpit cannot read the commands; None when no agent waits on one."""
    waiting = [session for session in related if waits_on_command(session)]
    if not waiting:
        return None
    return waiting[0].session_id, sorted(
        (entry | {"who": session.session_id} for session in waiting for entry in session.commands),
        key=lambda entry: entry["started_at"],
    )


# A session busy only through background work it started that has not changed for this long may hold work that
# ended or hangs; the sweeper looks at it every sweep (SPEC SWEEP-33).
QUIET_BUSY_AFTER = timedelta(hours=1)


def quiet_busy_since(session: Session, now: datetime) -> str | None:
    """When a live session whose turn is over, yet which counts as busy through background work it lists (moving) or
    waits on a command it left running (waits_on_command), last changed, once that is QUIET_BUSY_AFTER ago (SPEC
    SWEEP-33). Claude Code can go on listing a command that has ended, which keeps the session busy and its item in
    Busy or waiting on that command. None for the install's standing session."""
    if (
        not session.in_flight or not (moving(session) or waits_on_command(session)) or session.working_now
        or parts.is_standing(session.session_id)
    ):
        return None
    changed = rank.parse_time(session.updated_at)
    return _iso(changed) if changed is not None and now - changed >= QUIET_BUSY_AFTER else None


def work_activity(related: list[Session]) -> tuple[str, str]:
    """The visible agent state and, when no agent can work, its blocking reason."""
    if any(session.working_now for session in related):
        return "Working now", ""
    if any(moving(session) for session in related):
        return "Background work", ""
    if any(session.waits_on_dialog for session in related):
        if any(session.waits_on_dialog and "setup" in session.needs.lower() for session in related):
            return "Waiting for setup", "Waiting for setup"
        return "Waiting for approval", "Waiting for approval"
    for session in related:
        if rate_limited(session):
            return f"{config.PROVIDER_NAMES[session.provider]} rate limit", "Provider rate limit"
    if any(session.state == "failed" for session in related):
        return "Agent error", "Agent stopped with an error"
    if waiting_commands(related) is not None:
        return "Waits on a command", ""
    return ("Agent idle", "") if related else ("Status unavailable", "")


def _looks_like_id(who: str) -> bool:
    """A session uuid in `waiting_on`, whose session Cockpit no longer lists, rather than a name."""
    return re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", who) is not None


def sessions_of_steps(steps: list[dict[str, Any]]) -> dict[int, list[str]]:
    """Each item's sessions by its open `steps`: the session a step asks for, and for a step handed to an agent
    (its `handoff` attached) the session the user's message went to. The overview and move recommendations
    count an item's sessions as its `sessions` and these."""
    by_item: dict[int, list[str]] = {}
    for step in steps:
        for session_id in (step["session_id"], (step.get("handoff") or {}).get("session_id")):
            if session_id:
                by_item.setdefault(step["item_id"], []).append(session_id)
    return by_item


def open_steps_with_handoff(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every open step, a handed one with its `handoff` message, for `sessions_of_steps`."""
    steps = db.rows(conn.execute(f"SELECT s.* FROM steps s WHERE {OPEN}").fetchall())
    for step in steps:
        if step["handoff_message_id"]:
            step["handoff"] = get_message(conn, step["handoff_message_id"])
    return steps


def _on_board(
    item: dict[str, Any],
    queued_by_item: dict[int, int],
    asking_items: set[int],
    reading_items: set[int],
    working_items: set[int],
    handed_items: set[int],
    messaged_items: set[int],
    last_send_by_item: dict[int, str],
    untriaged: set[int],
    item_time: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """The item as `state.items` shows it, before its images are added."""
    return item | {
        "open_steps": queued_by_item.get(item["id"], 0),
        "ball": ball_holder(item, asking_items, reading_items, working_items, handed_items, messaged_items),
        # An open, unsnoozed step asks the user to act: a held ball with only results to read does not.
        "asks_user": item["id"] in asking_items,
        "last_agent_message_at": last_send_by_item.get(item["id"]),
        "untriaged": item["id"] in untriaged,
        "time_spent": item_time.get(item["id"]),
    }


def _writing_verdicts(conn: sqlite3.Connection) -> dict[int, str]:
    """The verdict the user gave each step's current text with Good writing or Hard to understand (FEEDBACK-8), by
    step id: the step card shows it pressed. Older duplicates on one text yield to the newest."""
    return dict(conn.execute(
        "SELECT w.step_id, w.verdict FROM writing_examples w WHERE w.kind = 'step'"
        " AND w.step_version_id = (SELECT MAX(v.id) FROM step_versions v WHERE v.step_id = w.step_id) ORDER BY w.id"
    ).fetchall())


def mention_refs(conn: sqlite3.Connection) -> Refs:
    """What a mention of another item in the page's text links to (SPEC UI-74): every item's title and project, and
    the item each step is on."""
    return Refs(
        {row["id"]: (row["title"], row["project"]) for row in conn.execute("SELECT id, title, project FROM items")},
        dict(conn.execute("SELECT id, item_id FROM steps").fetchall()),
    )


def _round_starts(conn: sqlite3.Connection, step_ids: list[int]) -> dict[int, str]:
    """When each step's image round began (SPEC NEXT-17): the previous step's creation, or the text the user
    answered before an agent rewrote this same step, whichever is later. The saved version on a message orders
    replies within one second. Further edits and ranking changes keep the round's images visible.
    A step put first with no answered version has no entry: every image on the item is from its round."""
    if not step_ids:
        return {}
    marks = ",".join("?" * len(step_ids))
    starts = {
        row[0]: row[1] for row in conn.execute(
            f"SELECT s.id, (SELECT MAX(o.created_at) FROM steps o WHERE o.item_id = s.item_id"
            f" AND (o.created_at < s.created_at OR (o.created_at = s.created_at AND o.id < s.id)))"
            f" FROM steps s WHERE s.id IN ({marks})", step_ids,
        ).fetchall() if row[1] is not None
    }
    # `+m.state` keeps SQLite on the step index; on a larger board it would otherwise read every queued, sending
    # or sent message through the state index.
    for step_id, at in conn.execute(
        "SELECT m.step_id, MAX(v.at) FROM messages m JOIN step_versions v ON v.id = m.step_version"
        f" WHERE m.step_id IN ({marks}) AND m.author = 'user' AND +m.state IN ('queued', 'sending', 'sent')"
        " AND m.dismissed_at IS NULL AND EXISTS (SELECT 1 FROM step_versions newer"
        " WHERE newer.step_id = m.step_id AND newer.id > v.id AND newer.actor != 'user')"
        " GROUP BY m.step_id", step_ids,
    ).fetchall():
        starts[step_id] = max(starts.get(step_id, at), at)
    return starts


def _rendered_step(step: dict[str, Any], revisions: dict[int, int], verdicts: dict[int, str], refs: Refs) -> dict[str, Any]:
    """The step with its text as HTML and its writing verdict (`verdicts`, from `_writing_verdicts`); `revisions` holds
    every shared page's revision by id, for its figures, and `refs` what its mentions of other items link to."""
    return step | {
        "writing_verdict": verdicts.get(step["id"]),
        "ask_html": markdown_inline_html(step["ask"], refs),
        # The why line is one line too, and its links show as links (SPEC NEXT-5).
        "why_html": markdown_inline_html(step["why"], refs),
        "body_html": step_markdown_html(step["body"], revisions, refs),
        # A draft is posted elsewhere as it stands, where a link to Cockpit's page means nothing.
        "draft_html": markdown_html(step["draft"], NO_REFS),
        "details": [detail | {"body_html": step_markdown_html(detail["body"], revisions, refs)} for detail in step["details"]],
        # A command put before NEXT-40 has no explanation; it shows without one.
        "command": step["command"] and step["command"] | {"explain_html": markdown_html(step["command"].get("explain", ""), refs)},
    }


def _record_closure(
    conn: sqlite3.Connection, kind: str, ref_id: int, item_id: int, action: str, actor: str, at: str, note: str
) -> None:
    conn.execute(
        "INSERT INTO closures (kind, ref_id, item_id, action, closed_by, closed_at, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, ref_id, item_id, action, actor, at, note),
    )


def _closed_recently(conn: sqlite3.Connection, now: datetime, refs: Refs) -> dict[str, list[dict[str, Any]]]:
    """Steps closed and items moved to stage done by an agent in the last day, and items archived in the last
    DONE_RECENT_DAYS, each with who closed it and the closer's note, or the user's reason from Close item: the user
    sees what agents closed and can undo it after the toast is gone (SPEC VIEW-4), and Finished this week lists the
    archived items beside the done ones (VIEW-20). All of them, with no cap: the sweeper checks every agent's close
    of the day from this list, and the page folds all but the newest few steps."""
    since = _iso(now - timedelta(hours=CLOSED_RECENT_HOURS))
    week = _iso(now - timedelta(days=DONE_RECENT_DAYS))
    # A close by anyone but the user has its closure row; the one at the step's closing time is this close.
    steps = db.rows(
        conn.execute(
            "SELECT s.id, s.item_id, s.ask, s.status, s.closed_at, COALESCE(c.closed_by, s.updated_by) AS closed_by,"
            " COALESCE(c.note, '') AS note, i.title AS item_title, i.project AS item_project FROM steps s JOIN items i ON i.id = s.item_id"
            " LEFT JOIN closures c ON c.kind = 'step' AND c.ref_id = s.id AND c.closed_at = s.closed_at"
            " WHERE s.status != 'open' AND s.closed_at >= ? ORDER BY s.closed_at DESC, s.id DESC",
            (since,),
        ).fetchall()
    )
    # An archived item closed when it was archived (a later put moves its updated_at, not this), with the reason of the user's Close item when that close is the
    # latest of the user's closes, Undos and archive edits of it since its latest close (events order by id, as two
    # in one second share their time); an item still at stage done, at the agent's closure that moved it there (the item's own
    # updated_at moves with every later put).
    items = db.rows(
        conn.execute(
            "SELECT * FROM ("
            " SELECT i.id, i.key, i.title, i.project, i.stage, i.merged_into, 'archived' AS action, i.archived_at AS closed_at,"
            " i.archived_by AS closed_by, COALESCE(c.note, (SELECT CASE WHEN e.kind = 'item.closed'"
            " THEN json_extract(e.data, '$.reason') END FROM events e WHERE e.item_id = i.id AND e.at >= (SELECT MAX(at)"
            " FROM item_finishes WHERE item_id = i.id AND how = 'close')"
            " AND (e.kind IN ('item.closed', 'item.reopened')"
            " OR (e.kind = 'item.edited' AND json_extract(e.data, '$.archived') IS NOT NULL))"
            " ORDER BY e.id DESC LIMIT 1), '') AS note FROM items i"
            " LEFT JOIN closures c"
            " ON c.kind = 'item' AND c.ref_id = i.id AND c.action = 'archived' AND c.closed_at = i.archived_at"
            " WHERE i.archived = 1 AND i.archived_at >= ?"
            " UNION ALL"
            " SELECT i.id, i.key, i.title, i.project, i.stage, i.merged_into, 'stage done', c.closed_at, c.closed_by, c.note FROM closures c"
            " JOIN items i ON i.id = c.ref_id"
            " WHERE c.kind = 'item' AND c.action = 'stage done' AND c.closed_at >= ? AND i.archived = 0"
            " AND i.stage = 'done' AND c.id = (SELECT MAX(id) FROM closures WHERE kind = 'item' AND ref_id = i.id)"
            ") ORDER BY closed_at DESC, id DESC",
            (week, since),
        ).fetchall()
    )
    return {"steps": [step | {"ask_html": markdown_inline_html(step["ask"], refs)} for step in steps], "items": items}


def how_done(conn: sqlite3.Connection, item_ids: list[int]) -> dict[int, dict[str, str]]:
    """Who moved each of these done items to stage done, and why, for Finished this week (SPEC VIEW-20): the user's
    Task done or closing answer (`note` the answer's text), or an agent's close with its note (VIEW-4), whichever came
    last since the item's latest move to done (`done_at`). The user's Undo of a Task done takes that one back, so an
    agent's close before it counts again. Events order by id, since two in one second share their time. An item
    moved there some other way, such as the user's stage edit, is left out."""
    if not item_ids:
        return {}
    marks = ",".join("?" * len(item_ids))
    rows = conn.execute(
        "SELECT e.item_id, e.kind, e.at, e.actor, e.data FROM events e JOIN items i ON i.id = e.item_id"
        f" WHERE e.item_id IN ({marks}) AND e.kind IN ('item.completed', {AGENT_CLOSES[1:-1]}, 'item.reopened')"
        " AND e.at >= COALESCE(i.done_at, '') ORDER BY e.id",
        item_ids,
    ).fetchall()
    ends: dict[int, list[dict[str, str]]] = {}
    for item_id, kind, at, actor, data in rows:
        fields = json.loads(data)
        entries = ends.setdefault(item_id, [])
        if kind == "item.reopened":
            users = [entry for entry in entries if entry["by"] == "user"]
            if fields["how"] == "complete" and users:
                entries.remove(users[-1])
            continue
        # A completion's note is its closing answer or the last message sent with Task done; older events may have no
        # "note".
        note = (fields["answer"] or fields.get("note") or "") if kind == "item.completed" else fields["note"] or ""
        entries.append({"by": actor, "note": note, "at": at})
    return {item_id: entries[-1] for item_id, entries in ends.items() if entries}


def closed_by_user(conn: sqlite3.Connection, now: datetime) -> dict[str, list[int]]:
    """The items the user closed in the last day that are still closed, by id (SPEC CONTROL-17): `finished`,
    ended with Task done, a closing answer or Close item and not reopened; `archived`, closed in All work: the
    user's latest edit of `archived` archived it, in that time, with no agent's archive after it. An item can be
    in both. The
    notice after a close counts them; the page adds and drops ids as the user closes and undoes, so a change
    it replays on a state that already holds it counts once."""
    since = _iso(now - timedelta(hours=CLOSED_RECENT_HOURS))
    finished = conn.execute(
        "SELECT DISTINCT f.item_id FROM item_finishes f JOIN items i ON i.id = f.item_id"
        " WHERE f.reopened_at IS NULL AND f.at >= ? AND (i.archived = 1 OR i.stage = 'done') ORDER BY f.item_id",
        (since,),
    ).fetchall()
    archived = conn.execute(
        "SELECT DISTINCT e.item_id FROM events e JOIN items i ON i.id = e.item_id"
        " WHERE e.at >= ? AND e.actor = 'user' AND e.kind = 'item.edited' AND i.archived = 1"
        " AND EXISTS (SELECT 1 FROM json_each(e.data, '$.fields') WHERE value = 'archived')"
        " AND COALESCE(json_extract(e.data, '$.archived'), 1) = 1"
        " AND NOT EXISTS (SELECT 1 FROM events later WHERE later.id > e.id AND later.item_id = e.item_id"
        " AND later.actor = 'user' AND later.kind = 'item.edited'"
        " AND EXISTS (SELECT 1 FROM json_each(later.data, '$.fields') WHERE value = 'archived'))"
        " AND NOT EXISTS (SELECT 1 FROM closures c WHERE c.kind = 'item' AND c.ref_id = i.id"
        " AND c.action = 'archived' AND c.closed_at > e.at)"
        " ORDER BY e.item_id",
        (since,),
    ).fetchall()
    return {"finished": [row[0] for row in finished], "archived": [row[0] for row in archived]}


def steps_closed(conn: sqlite3.Connection, since: datetime) -> list[dict[str, Any]]:
    """When each step closed since `since`, and whether done or dismissed: the Usage page counts them per day
    (SPEC SESSION-14). A step reopened and closed again counts at its last close."""
    return db.rows(conn.execute(
        "SELECT closed_at, status FROM steps WHERE status != 'open' AND closed_at >= ? ORDER BY closed_at",
        (_iso(since),),
    ).fetchall())


def step_targets(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The session target of each step on the page, one per step."""
    return [step["target"] for group in ("queue", "ready_next", "snoozed", "with_agents")
            for step in state[group] if step["target"] is not None]


def _last_sends(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[int, str]]:
    """When an agent last sent a message, by session and by item."""
    # Read without the recent-history limit, so the sweep's flood guard sees every earlier send.
    by_session: dict[str, str] = {}
    by_item: dict[int, str] = {}
    for record in conn.execute(
        "SELECT session_id, item_id, MAX(created_at) AS at FROM messages"
        " WHERE author LIKE 'agent:%' GROUP BY session_id, item_id"
    ).fetchall():
        if record["session_id"]:
            sid = record["session_id"]
            by_session[sid] = max(by_session.get(sid, ""), record["at"])
        if record["item_id"] is not None:
            by_item[record["item_id"]] = max(by_item.get(record["item_id"], ""), record["at"])
    return by_session, by_item


def _work_items(
    conn: sqlite3.Connection, items: dict[int, dict[str, Any]], shown: dict[int, dict[str, Any]], opened: set[int],
    ordered: dict[str, list[dict[str, Any]]], by_session: dict[str, Session], names: dict[str, str],
    timers: dict[int, dict[str, Any]], last_send_by_item: dict[int, str], now: datetime,
) -> list[dict[str, Any]]:
    """The items `state.items` lists, newest first, with who holds each and its group, before their attachments:
    what the page and the sweep's board both read. `ordered` is `_ranked_open`'s, handed steps with their `handoff`;
    `opened` as for `page_state`."""
    item_time: dict[int, dict[str, Any]] = {}
    for timer in timers.values():
        spent = item_time.setdefault(timer["item_id"], {"seconds": 0, "started_at": None})
        spent["seconds"] += timer["seconds"]
        spent["started_at"] = spent["started_at"] or timer["started_at"]
    queued_by_item: dict[int, int] = {}
    for step in ordered["queue"] + ordered["ready_next"]:
        queued_by_item[step["item_id"]] = queued_by_item.get(step["item_id"], 0) + 1
    asking_items = {step["item_id"] for step in ordered["queue"] + ordered["ready_next"] if not is_read(step)}
    reading_items = {step["item_id"] for step in ordered["queue"] + ordered["ready_next"] if is_read(step)}
    handed_items = {step["item_id"] for step in ordered["with_agents"]}
    messaged_items = messaged_item_ids(conn, now)
    step_sessions = sessions_of_steps([step for group in ordered.values() for step in group])
    # A session Cockpit does not list (an interactive one, with no job file) may be working: only a listed one
    # shows that its work stopped, as in `stalled_since`.
    working_items = {
        item["id"] for item in items.values()
        if any(
            session_id not in by_session or working(by_session[session_id])
            for session_id in item["sessions"] + step_sessions.get(item["id"], [])
        )
    }
    untriaged = untriaged_ids(conn)
    item_list = [
        _on_board(
            item, queued_by_item, asking_items, reading_items, working_items, handed_items, messaged_items, last_send_by_item,
            untriaged, item_time,
        ) | {"off_all_work": not on_all_work(item, now)}
        for item in shown.values()
        if on_all_work(item, now) or item["id"] in opened
    ]
    item_list.sort(key=lambda item: item["updated_at"], reverse=True)
    # A snoozed result to read keeps its item from stalling only when nothing else holds it (VIEW-2): an item
    # handed to an agent, or waiting on one, still stalls when that agent stops.
    agent_held = handed_items | {
        item["id"] for item in items.values() if any(entry["kind"] == "agent" for entry in item["waiting_on"])
    }
    snoozed_items = {
        step["item_id"] for step in ordered["snoozed"] if not is_read(step) or step["item_id"] not in agent_held
    }
    snoozed_until = {step["item_id"]: step["snoozed_until"] for step in ordered["snoozed"]}
    handed_asks = {step["item_id"]: step["ask"] for step in ordered["with_agents"]}
    session_names_by_id = {session_id: name for session_id, name in names.items() if name}
    for item in item_list:
        # The page's lamp counts these with the item's own sessions, as working_items does (VIEW-2).
        item["step_sessions"] = list(dict.fromkeys(step_sessions.get(item["id"], [])))
        item["stalled_since"] = stalled_since(
            item, item["step_sessions"], item["id"] in snoozed_items, item["id"] in messaged_items, by_session, now
        )
        # The sessions the item's work is with, which the sweep's lists also name for a session (sweep_lists).
        held_by = item["sessions"] + [entry["who"] for entry in item["waiting_on"] if entry["kind"] == "agent"]
        item["related_sessions"] = list(dict.fromkeys(held_by + item["step_sessions"]))
        related = [by_session[sid] for sid in item["related_sessions"] if sid in by_session]
        item["activity"], blocked = work_activity(related)
        active = any(moving(session) for session in related)
        item |= work_group(item, handed_asks, session_names_by_id, active, blocked, waiting_commands(related), now,
                           snoozed_until.get(item["id"]), item["id"] in messaged_items)
    return item_list


def _listed_sessions(
    conn: sqlite3.Connection, sessions: list[Session], items: dict[int, dict[str, Any]], shown: dict[int, dict[str, Any]],
    item_list: list[dict[str, Any]], archives: dict[str, dict[str, Any]], recent_since: str,
) -> list[Session]:
    """The sessions `state.sessions` lists, newest first."""
    # The sessions of hidden items stay off the page with their items, unless a listed item has them too.
    hidden_sessions = {
        session_id for item_id, item in items.items() if item_id not in shown for session_id in item["sessions"]
    } - {session_id for item in item_list for session_id in item["sessions"]}
    # Looked up once: the page passes every session Cockpit ever removed, and each lookup builds the session anew.
    standing = parts.standing()
    standing_id = standing.session_id if standing else None
    # From the items already read: `_names_on_page` looked names up by them, and an item may have reopened since.
    handover_sources = {
        session_id for item in items.values() if item["stage"] != "done" for session_id in item["sessions"]
    } & {row[0] for row in conn.execute("SELECT source_session_id FROM session_handovers")}
    return [
        session
        for session in sorted(sessions, key=lambda session: session.updated_at, reverse=True)
        # A session Cockpit took off `claude agents` is finished, whatever state its transcript last showed.
        if (
            session.alive or (session.state == "blocked" and not session.removed_at)
            or session.updated_at >= recent_since or session.session_id == standing_id
            or session.session_id in handover_sources
        )
        and archives.get(session.session_id, {}).get("state") != "archived"
        and session.session_id not in hidden_sessions
    ]


def _names_on_page(
    conn: sqlite3.Connection, sessions: list[Session], items: dict[int, dict[str, Any]],
    ordered: dict[str, list[dict[str, Any]]], messages: list[dict[str, Any]], recent_since: str,
) -> dict[str, str]:
    """`shown_session_names` for the sessions `page_state` or `sweep_state` can name: those `_listed_sessions` may list,
    and those an item, a step or a failed message refers to. Most of `sessions` are ones Cockpit remembers after their
    removal, which nothing on the page names, so looking all of them up would slow each page read."""
    referred = {session_id for item in items.values() for session_id in item["sessions"]}
    referred |= {entry["who"] for item in items.values() for entry in item["waiting_on"] if entry["kind"] == "agent"}
    referred |= {step["session_id"] for steps in ordered.values() for step in steps}
    referred |= {message["session_id"] for message in messages if message["state"] == "failed"}
    if standing := parts.standing():
        referred.add(standing.session_id)
    return shown_session_names(conn, [
        session for session in sessions
        if not session.removed_at or session.updated_at >= recent_since or session.session_id in referred
    ])


def sweep_state(conn: sqlite3.Connection, sessions: list[Session], now: datetime) -> dict[str, Any]:
    """The part of `page_state` the sweep's board (`sweep_lists.board_part`) and its wake poll read, built by the same
    helpers without the rest of the page: its items and sessions lack the page's rendered and per-card fields."""
    hidden = parts.hidden_items(conn)
    items = _page_items(conn, hidden, set(), now)
    shown = {item_id: item for item_id, item in items.items() if item_id not in hidden}
    ordered = _ranked_open(conn, shown, now)
    recent_since = _iso(now - timedelta(hours=SESSION_RECENT_HOURS))
    names = _names_on_page(conn, sessions, items, ordered, [], recent_since)
    for step in ordered["with_agents"]:
        step["handoff"] = get_message(conn, step["handoff_message_id"])
    by_session = {session.session_id: session for session in sessions}
    _, last_send_by_item = _last_sends(conn)
    archives = archive_states(conn, {session.session_id for session in sessions if session.alive})
    item_list = _with_attachments(
        conn, _work_items(conn, items, shown, set(), ordered, by_session, names, _timers(conn), last_send_by_item, now)
    )
    return {
        "items": item_list,
        "sessions": [
            as_dict(session) | {
                "name": names[session.session_id],
                "close_refusal": close_refusal(conn, session) if session.alive else None,
                "quiet_busy_since": quiet_busy_since(session, now),
            }
            for session in _listed_sessions(conn, sessions, items, shown, item_list, archives, recent_since)
        ],
        "waiting_sessions": [as_dict(session) | {"name": names[session.session_id]} for session in at_dialogs(sessions)],
        "recent_archives": recent_archives(conn, now),
    }


def _chip_titles(groups: Iterable[list[dict[str, Any]]]) -> None:
    """Fill missing titles on older cards from local URL overrides without editing their review history."""
    path = config.LINK_TITLES_PATH
    try:
        titles = json.loads(path.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        log.error("reading the link titles in %s failed: %r", path, exc)
        return
    if not isinstance(titles, dict) or not all(isinstance(title, str) for title in titles.values()):
        log.error("%s is not an object of URLs to titles", path)
        return
    for steps in groups:
        for step in steps:
            for link in step["core_links"]:
                if not link.get("title") and link["url"] in titles:
                    link["title"] = titles[link["url"]]


def page_state(
    conn: sqlite3.Connection, me: str, sessions: list[Session], warnings: list[str], checkouts_dir: Path,
    opened: set[int],
) -> dict[str, Any]:
    """Everything the page and `cockpit get` show, in one response. `opened`: the items the page opened by their id,
    which it then shows like any other item: one a part keeps off the main page, or one done before All work's days
    (SPEC UI-74), so its card holds its links and pages."""
    now = datetime.now(UTC)
    recent_since = _iso(now - timedelta(hours=SESSION_RECENT_HOURS))
    hidden = parts.hidden_items(conn)
    items = _page_items(conn, hidden, opened, now)
    shown = {item_id: item for item_id, item in items.items() if item_id not in hidden or item_id in opened}
    revisions = dict(conn.execute("SELECT id, revision FROM item_pages").fetchall())
    verdicts = _writing_verdicts(conn)
    refs = mention_refs(conn)
    ordered = {
        group: [_rendered_step(step, revisions, verdicts, refs) for step in steps] for group, steps in _ranked_open(conn, shown, now).items()
    }
    _chip_titles(ordered.values())
    rounds = _round_starts(conn, [step["id"] for steps in ordered.values() for step in steps])
    for steps in ordered.values():
        for step in steps:
            step["round_from"] = rounds.get(step["id"])
    # Every failed message that is not dismissed stays listed with its Retry,
    # and every one that waits for its session's turn or for a place, however
    # many messages came after it; a dismissed one shows like any other message
    # while it is among the newest, so the list does not grow.
    # The user's own messages of the last day all stay, for the work list's
    # Your latest message view.
    messages = db.rows(conn.execute(
        "SELECT * FROM messages WHERE (state = 'failed' AND dismissed_at IS NULL)"
        " OR (state = 'queued' AND (waits_since IS NOT NULL OR capacity_since IS NOT NULL))"
        " OR (author = 'user' AND created_at >= ?)"
        " OR id IN (SELECT id FROM messages ORDER BY id DESC LIMIT ?) ORDER BY id DESC",
        (recent_since, RECENT_MESSAGES),
    ).fetchall())
    by_session = {session.session_id: session for session in sessions}
    names = _names_on_page(conn, sessions, items, ordered, messages, recent_since)
    session_names = {session_id: f'session "{name}"' for session_id, name in names.items() if name}
    dialogs = open_dialogs(sessions)

    def target(step: dict[str, Any]) -> dict[str, Any] | None:
        session_id = step["session_id"] or (step["item"]["sessions"][0] if step["item"]["sessions"] else None)
        if session_id is None:
            return None
        session = by_session.get(session_id)
        return {
            "session_id": session_id,
            "provider": session.provider if session else "claude",
            # The short id `claude attach` takes; empty for a session no longer on this machine.
            "id": session.id if session else "",
            "name": names[session.session_id] if session else "",
            "state": session.state if session else "unknown",
            "alive": session.alive if session else False,
            "working_now": session.working_now if session else False,
            # The server never archives the sweep's session on a Done; the page predicts the same from this.
            "is_sweep": session is not None and session.name in SWEEP_SESSION_NAMES,
            "standing": session is not None and parts.is_standing(session.session_id),
            # What the page's turn picker names for a session no longer in the page's session list.
            "effort": session.effort if session else "",
            "account": session.account if session else "",
        }

    runs = latest_runs(conn, [step["id"] for group in ordered.values() for step in group])
    # The page ticks a running timer from `started_at`, so the state changes only when a timer
    # starts or stops, not on every poll.
    timers = _timers(conn)
    efforts = _item_efforts(conn, {step["item_id"] for group in ordered.values() for step in group}, now)
    # The page's Take moves the same step back to ready next as `_take_place`.
    started = _started_in_place(conn)
    for group in ordered.values():
        for step in group:
            step["target"] = target(step)
            step["run"] = runs.get(step["id"])
            step["timer"] = timers.get(step["id"])
            step["effort"] = dict(efforts.get(step["item_id"], NO_EFFORT))
            step["user_on_it"] = bool(step["timer"] and step["timer"]["started_at"])
            step["started_in_place"] = step["id"] in started
    for step in ordered["with_agents"]:
        step["handoff"] = get_message(conn, step["handoff_message_id"])

    # Blocked and waiting lists the sessions at a dialog in their terminal, even with a step in the user's view:
    # only an answer to the dialog moves one on (SPEC PERM-8). A session that stopped to ask the user something
    # reaches them as a step (questions.py). The Markdown is for agents (`cockpit get --json`), the HTML for the page.
    waiting_sessions = []
    for session in at_dialogs(sessions):
        text = last_message(session.session_id)
        waiting_sessions.append(as_dict(session) | {
            "name": names[session.session_id], "last_message": text, "last_message_html": markdown_html(text, refs),
        })
    last_send_by_session, last_send_by_item = _last_sends(conn)
    archives = archive_states(conn, {session.session_id for session in sessions if session.alive})
    move_waits = {row["session_id"]: row["account"] for row in conn.execute("SELECT session_id, account FROM session_move_waits")}
    queue = ordered["queue"]
    item_list = _with_attachments(conn, _work_items(conn, items, shown, opened, ordered, by_session, names, timers, last_send_by_item, now))
    listed_items = {item["id"] for item in item_list}
    listed_sessions = _listed_sessions(conn, sessions, items, shown, item_list, archives, recent_since)
    listed_session_ids = {session.session_id for session in listed_sessions}
    starts = session_starts(conn, listed_session_ids)
    ended = how_done(conn, [item["id"] for item in item_list if item["stage"] == "done"])
    for item in item_list:
        item["ended"] = ended.get(item["id"]) if item["stage"] == "done" else None
        # The card shows both with their mentions of other items as links (UI-74).
        item["summary_html"] = mentions_html(item["summary"], refs)
        item["agent_summary_html"] = mentions_html(item["agent_summary"], refs)

    balls = [item["ball"] for item in item_list]
    in_progress_ids = {
        item["id"] for item in item_list if not item["archived"] and item["stage"] != "done" and item["ball"] != "you"
    }
    sweep = db.kv_get(conn, "last_sweep")
    running = sweep_running(conn, now) is not None
    state_warnings = list(warnings) + newer_database_warnings(conn) + unlinked_warnings(conn)
    closed_recently = _closed_recently(conn, now, refs)
    closed = closed_by_user(conn, now)
    if sweep is not None and not sweep["finished_at"] and not running:
        state_warnings += stopped_sweep_warnings(conn, sweep, now)
    return {
        "now": db.now_iso(),
        # The same moment where the user is: goals tied to hours of the day hold by this clock (SPEC RANK-20).
        "local_now": now.astimezone(config.setup().timezone).strftime("%A %Y-%m-%d %H:%M ") + config.setup().timezone.key,
        "me": me,
        # The state of each pull request the page links to, by `owner/repo#number`, for the links' icons (NEXT-66).
        "pull_states": github.pull_states(conn),
        "counts": {
            "waiting_on_user": len(queue),
            "sessions_waiting": len(waiting_sessions),
            "agents_working": len(working_sessions(sessions)),
            "working_limit": WORKING_LIMIT,
            # The deliveries that wait for a place among the working sessions (SPEC SESSION-23).
            "waiting_for_place": conn.execute(
                "SELECT COUNT(*) FROM messages WHERE state = 'queued' AND capacity_since IS NOT NULL"
            ).fetchone()[0],
            **{ball: balls.count(ball) for ball in BALLS},
            "busy": sum(1 for item in item_list if item["group"] == "busy"),
            "waiting": sum(1 for item in item_list if item["group"] == "waiting"),
            "later": sum(1 for item in item_list if item["group"] == "later"),
            "ready_next": len(ordered["ready_next"]),
            "snoozed": len(ordered["snoozed"]),
            "with_agents": len(ordered["with_agents"]),
            "stalled": sum(1 for item in item_list if item["stalled_since"]),
            "failed_messages": conn.execute(
                "SELECT COUNT(*) FROM messages WHERE state = 'failed' AND dismissed_at IS NULL"
            ).fetchone()[0],
            "closed_by_user": len(set(closed["finished"]) | set(closed["archived"])),
        },
        "oldest_waiting_minutes": (
            int((now - min(rank.parse_time(step["queued_at"]) for step in queue)).total_seconds() // 60)  # ty: ignore[invalid-argument-type]
            if queue
            else None
        ),
        "queue": queue,
        "ready_next": ordered["ready_next"],
        "snoozed": ordered["snoozed"],
        "with_agents": ordered["with_agents"],
        "closed_recently": closed_recently,
        "closed_by_user": closed,
        "waiting_sessions": waiting_sessions,
        "items": item_list,
        # The ended items `items` leaves out (closed, or done long ago) whose sessions the page lists, so a session
        # of an ended task on no open item goes by the task's title (SPEC VIEW-3).
        "ended_items": [
            item
            for item in db.rows(conn.execute("SELECT id, title, sessions, updated_at, archived FROM items").fetchall())
            if item["id"] not in listed_items and any(session_id in listed_session_ids for session_id in item["sessions"])
        ],
        "goals": goal_list(conn),
        "sessions": [
            as_dict(session)
            | {
                "name": names[session.session_id],
                "is_sweep": session.name in SWEEP_SESSION_NAMES
                or starts.get(session.session_id, {}).get("new_name") in SWEEP_SESSION_NAMES,
                **parts.standing_fields(session.session_id, session.alive),
                # Who started it and when, from the message Cockpit started it with; None for a session started
                # in a terminal, so a session on no item says where it came from (SPEC VIEW-3).
                "started": starts.get(session.session_id),
                "last_agent_message_at": last_send_by_session.get(session.session_id),
                "archive": archives.get(session.session_id),
                # Why the sweeper cannot close it now; None when it can (SPEC SESSION-13).
                "close_refusal": close_refusal(conn, session) if session.alive else None,
                "quiet_busy_since": quiet_busy_since(session, now),
                # A move the user asked for waits for this account to take it (moves.wait); None means there is no
                # pending move.
                "move_waits": move_waits.get(session.session_id),
            }
            for session in listed_sessions
        ],
        "background": background_work(listed_sessions, starts, item_list),
        # The user's archives of the last two days, for the sweep to check (SPEC SESSION-4).
        "recent_archives": recent_archives(conn, now),
        "linked_sessions": [row[0] for row in conn.execute(
            "SELECT DISTINCT s.value FROM items i, json_each(i.sessions) s WHERE i.archived = 0 ORDER BY s.value"
        )],
        "messages": [
            message | {
                "failure": failure_sentence(message, session_names) if message["state"] == "failed" else None,
                "behind_dialog": behind_dialog(message, dialogs),
            }
            for message in messages
        ],
        "unread_feedback": conn.execute("SELECT COUNT(*) FROM feedback WHERE read_at IS NULL").fetchone()[0],
        "timer": _running_timer(conn, timers),
        # The user's last input on any page, which the page counts as activity, and the count of inputs (SPEC TRACK-5).
        "input": _input(conn),
        # The question after a timer stopped for no activity, while the user has not answered it (SPEC TRACK-5).
        "away": _away(conn),
        "last_sweep": sweep,
        "sweep_running": running,
        "sweep_times": patterns.sweep_times(conn, patterns.SWEEP_TIME_DAYS, now),
        "sweep_time_days": patterns.SWEEP_TIME_DAYS,
        # The sweeper's list, less the work since closed or now waiting on the user (SPEC VIEW-17).
        "in_progress": [
            entry for entry in (db.kv_get(conn, "in_progress") or {"entries": []})["entries"]
            if entry["item_id"] in in_progress_ids
        ],
        "checkouts": checkouts(conn, checkouts_dir),
        # Comments on shared pages that go with the user's answer to their step (SPEC NEXT-38).
        "page_comments": unsent_step_comments(conn),
        # Choices on shared pages that go with the user's answer to their step (SPEC NEXT-48).
        "page_choices": unsent_step_choices(conn),
        "warnings": state_warnings,
    }
