"""The feed behind a phone widget (SPEC API-10).

Claude's phone app makes Home Screen widgets that read a website the user approves, but not one that needs a key. The
feed is therefore a link whose secret is its path: `<public_origin>/p/<token>` on the public host, the same shape as a
shared page's link, so the reverse proxy passes it as it is. It answers JSON with the top of the user's queue and the
cards above it, and nothing else: no step bodies, no item fields beyond the title.

Only the user makes the link, from the Settings page, since the answer holds the link. The user or a session can turn
it off, which ends that link for good; making it again gives a new one.
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import UTC, datetime
from typing import Any

from cockpit import db, rank, store, top_cards

KEY = "widget_token"
# The queue's four places (store.QUEUE_LIMIT); a widget has room for no more. The queue can hold more for a while
# (woken snoozes, reopened steps), which the count still includes.
SHOWN = store.QUEUE_LIMIT


def is_on(conn: sqlite3.Connection) -> bool:
    return db.kv_get(conn, KEY) is not None


def token(conn: sqlite3.Connection) -> str:
    """The feed's token, made on the first call."""
    with db.durable_transaction(conn):
        found = db.kv_get(conn, KEY)
        if found is None:
            found = secrets.token_urlsafe(32)
            db.kv_set(conn, KEY, found)
    return found


def turn_off(conn: sqlite3.Connection) -> None:
    with db.durable_transaction(conn):
        conn.execute("DELETE FROM kv WHERE key = ?", (KEY,))


def matches(conn: sqlite3.Connection, candidate: str) -> bool:
    found = db.kv_get(conn, KEY)
    return found is not None and secrets.compare_digest(found.encode(), candidate.encode())


def feed(conn: sqlite3.Connection, now: datetime, origin: str) -> dict[str, Any]:
    queue = store.queue(conn, now)
    steps = queue[:SHOWN]
    titles = {row["id"]: row["title"] for row in conn.execute(
        f"SELECT id, title FROM items WHERE id IN ({','.join('?' * len(steps))})", [step["item_id"] for step in steps]
    )}
    oldest = min((rank.parse_time(step["queued_at"]) for step in queue), default=None)
    return {
        "checked_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cockpit": origin,
        "top_cards": [card["title"] for card in top_cards.showing(conn, now)],
        "waiting_on_you": len(queue),
        "oldest_waiting_minutes": None if oldest is None else int((now - oldest).total_seconds() // 60),
        "queue": [
            {"task": titles[step["item_id"]], "ask": step["ask"], "link": f"{origin}/#item/{step['item_id']}"}
            for step in steps
        ],
    }


def prompt(url: str) -> str:
    """What the user pastes into the Claude app to make the widget."""
    return (
        "Make me a Home Screen widget for my Cockpit queue, the cards waiting on me.\n\n"
        f"On each refresh, read this JSON: {url}\n\n"
        "- Show `waiting_on_you` large, with the word \"waiting\".\n"
        "- List the `queue` entries in order: `task` in bold, `ask` below it. Each entry opens its `link`.\n"
        "- When `top_cards` has entries, show them above the queue, one line each.\n"
        "- Show `checked_at` small, in my local time.\n"
        "- A tap anywhere else opens `cockpit`.\n"
        "- When the link answers 404, show \"Feed turned off\".\n\n"
        "Keep it plain: no other text, no summaries."
    )
