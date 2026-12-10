"""The lists of work a sweep judges, which `cockpit get` and `cockpit sweep board` both print (SPEC SWEEP-16): one set
of rules picks them from the page's state, so both commands show the same work."""

from datetime import datetime
from typing import Any

from cockpit import rank

# `cockpit get` lists live sessions idle this long for the sweeper to judge (SPEC SESSION-13). Claude Code closes a
# background session after about an hour idle, but not one that watches an artifact it published or has a queued task,
# so the ones still running past the hour are those.
IDLE_LISTED_SECONDS = 60 * 60
# Stalled agent work (SPEC SWEEP-20) is listed by priority, then the longest stalled first.
STALL_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
# The waiting work unchanged this long is listed for the sweeper's review (SPEC SWEEP-21), at most WAITING_REVIEW_MAX
# of it, the longest unchanged first. Work waiting on a command of a quiet-busy session is left out: the quiet list
# already shows that session, and the sweep fixes it there (SPEC SWEEP-33).
WAITING_REVIEW_AFTER_HOURS = 24
WAITING_REVIEW_MAX = 10

# The fields of an item and of a session that the lists print, which is all the board sends of them.
ITEM_FIELDS = (
    "id", "key", "title", "priority", "stage", "group", "ball", "archived", "untriaged", "sessions", "related_sessions",
    "summary", "stalled_since", "last_agent_message_at", "updated_at", "tip", "tip_at", "wait",
)
SESSION_FIELDS = (
    "id", "session_id", "name", "state", "alive", "close_refusal", "updated_at", "in_flight", "pid", "busy_with",
)
ARCHIVE_FIELDS = (
    "session_id", "asked_at", "step_id", "item_id", "cancelled_at", "revived_at", "failure", "stopped_at",
)


def untriaged(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted((item for item in items if item["untriaged"]), key=lambda item: item["id"])


def idle(sessions: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    return sorted(
        (
            session for session in sessions
            if session["alive"] and session["close_refusal"] is None and session.get("quiet_busy_since") is None
            and (now - rank.parse_time(session["updated_at"])).total_seconds() >= IDLE_LISTED_SECONDS  # ty: ignore[unsupported-operator]
        ),
        key=lambda session: session["updated_at"],
    )


def quiet(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (session for session in sessions if session.get("quiet_busy_since")),
        key=lambda session: session["quiet_busy_since"],
    )


def stalled(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (item for item in items if item["stalled_since"]),
        key=lambda item: (STALL_ORDER[item["priority"]], item["stalled_since"]),
    )


def unmoved(items: list[dict[str, Any]], snoozed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open work no one has the next move on that the untriaged list does not already hold, such as an agent's note
    left with no session, wait or step. With stalled work it fills Waiting's Stuck part (SPEC VIEW-33). An item whose
    step the user snoozed has its next move: the step comes back to the user when it wakes."""
    snoozed_items = {step["item_id"] for step in snoozed}
    return sorted(
        (
            item for item in items
            if item["ball"] == "nobody" and not item["archived"] and not item["untriaged"]
            and item["id"] not in snoozed_items
        ),
        key=lambda item: item["updated_at"],
    )


def waiting_review(items: list[dict[str, Any]], sessions: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    quiet_sessions = {session["session_id"] for session in quiet(sessions)}
    return sorted(
        (
            item for item in items
            # Later is work no one moves that Waiting held before (SPEC VIEW-33); old notes there still get a look.
            if item["group"] in ("waiting", "later") and not item["archived"]
            # An older server's board sends no wait; such an item stays listed, as before.
            and not (item.get("wait") == "command" and quiet_sessions & set(item["related_sessions"]))
            and (now - rank.parse_time(item["updated_at"])).total_seconds() >= WAITING_REVIEW_AFTER_HOURS * 3600  # ty: ignore[unsupported-operator]
        ),
        key=lambda item: item["updated_at"],
    )[:WAITING_REVIEW_MAX]


def board_part(state: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The part of the page's state that the lists read, in the fields they print: the items and sessions some list
    shows, in the state's order, so the lists picked again from it come out the same."""
    items, sessions = state["items"], state["sessions"]
    listed_sessions = idle(sessions, now) + quiet(sessions)
    shown_sessions = {session["session_id"] for session in listed_sessions}
    listed_items = (
        untriaged(items) + stalled(items) + unmoved(items, state["snoozed"]) + waiting_review(items, sessions, now)
        + [item for item in items if shown_sessions & set(item["related_sessions"])]
    )
    shown_items = {item["id"] for item in listed_items}
    # The stalled list names the state of each session on a stalled item.
    shown_sessions |= {session_id for item in stalled(items) for session_id in item["sessions"]}
    return {
        "items": [
            {key: item[key] for key in ITEM_FIELDS} | {"images": [{"id": image["id"]} for image in item["images"]]}
            for item in items if item["id"] in shown_items
        ],
        "sessions": [
            {key: session[key] for key in SESSION_FIELDS} | {"quiet_busy_since": session.get("quiet_busy_since")}
            for session in sessions if session["session_id"] in shown_sessions
        ],
        "waiting_sessions": [
            {key: session[key] for key in ("id", "session_id", "name", "needs", "detail")}
            for session in state["waiting_sessions"]
        ],
        # A failed stop's raw diagnostic can quote the agent CLI's output, account names included; `cockpit get`
        # prints it.
        "recent_archives": [
            {key: archive[key] for key in ARCHIVE_FIELDS}
            | {"failure": "the stop failed (`cockpit get` has the error)" if archive["failure"] else archive["failure"]}
            for archive in state["recent_archives"]
        ],
    }
