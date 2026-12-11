"""Scheduled prompts (SPEC BG-14): a prompt Cockpit starts as a new session in a checkout, daily or weekly at a time
in the user's zone (setup.toml's `timezone`).

A session puts a schedule by its `name` with `cockpit schedule put`. Every CHECK_SECONDS Cockpit looks for a schedule
whose latest time (its slot) is newer than the slot it last ran (`last_slot`), by date and time of day: the last slot
is read in the zone it was recorded in (`last_zone`), so a change of the user's zone starts no slot again whose date and
time already ran, and a slot of a zone ahead of the old one may be skipped. For it, in one transaction, it puts an
item for the run (`note:schedule-<name>-<date>-<HHMM>`, in the schedule's project), queues the prompt as a message that starts a
new session on that item, and records the slot; the message goes out after the transaction commits. The slot recorded
in the same transaction as the message is what keeps a slot from starting twice, also across a restart. In that
transaction the new run's item also takes in the schedule's earlier runs still open that the user never answered
(`_unanswered_runs`), so a schedule the user lets run shows one item, not one per day.

A put of a new schedule, or one whose time changed, records the latest slot already past, so a put never starts a run
at once. After Cockpit was down over a slot, the next check starts that slot's run once, late; older slots it missed
are skipped. Resuming a paused schedule skips the slots that passed while it was paused.

A run that cannot be queued keeps its slot unrecorded, so the next check tries again; its error stays on the schedule
and shows as a warning on the page until a run is queued. A queued run that fails to deliver shows as any failed
message does.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cockpit import db, projects, store
from cockpit.config import user_name
from cockpit.failures import failure_reason

log = logging.getLogger(__name__)

CHECK_SECONDS = 60
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
EVERY = ("daily", "weekly")
PROMPT_LIMIT = 8000
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# A run's item is titled "<title> <d Mon>"; the longest date this adds, checked against the title limit at put time.
LONGEST_DATE = "30 Sep"
# What follows the schedule's name in a run's item key, as a GLOB: a schedule named "review" matches no run of
# "review-2".
RUN_KEY_DATE = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9]"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(STAMP)


def _wall(moment: datetime) -> str:
    """A local time's date and time of day, which sort as text."""
    return moment.strftime("%Y-%m-%dT%H:%M")


def _ran(schedule: dict[str, Any], slot: datetime) -> bool:
    """Whether the slot's date and time are at or before the last slot's, read in the zone that one was recorded in."""
    last = datetime.strptime(schedule["last_slot"], STAMP).replace(tzinfo=UTC)
    return _wall(slot) <= _wall(last.astimezone(ZoneInfo(schedule["last_zone"])))


def _skipped(schedule: dict[str, Any], slot: datetime, zone: ZoneInfo) -> tuple[str, str]:
    """The last slot and zone to record for a put or resume that skips to `slot`; after a move to a zone behind, a
    later date and time may already have run, and that one stays."""
    if _ran(schedule, slot):
        return schedule["last_slot"], schedule["last_zone"]
    return _stamp(slot), zone.key


def fill_zones(conn: sqlite3.Connection, zone: ZoneInfo) -> None:
    """Give the schedules recorded before `last_zone` existed the zone in effect now."""
    with db.transaction(conn):
        filled = conn.execute("UPDATE schedules SET last_zone = ? WHERE last_zone IS NULL", (zone.key,)).rowcount
    if filled:
        log.warning("recorded %s as the zone of the last slot of %d scheduled prompt(s)", zone.key, filled)


def _clock(text: str) -> time:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", text)
    if match is None:
        raise store.Invalid(f"`at` is a time of day as HH:MM, such as 09:00, not {text!r}")
    return time(int(match[1]), int(match[2]))


def latest_slot(schedule: dict[str, Any], now: datetime, zone: ZoneInfo) -> datetime:
    """The schedule's latest time at or before `now`, in the user's zone."""
    local = now.astimezone(zone)
    day = local.date()
    if schedule["every"] == "weekly":
        day -= timedelta(days=(day.weekday() - schedule["weekday"]) % 7)
    slot = datetime.combine(day, _clock(schedule["at"]), zone)
    if slot.astimezone(UTC) > now.astimezone(UTC):
        slot = datetime.combine(day - timedelta(days=1 if schedule["every"] == "daily" else 7), _clock(schedule["at"]), zone)
    return slot


def next_slot(schedule: dict[str, Any], now: datetime, zone: ZoneInfo) -> datetime:
    """The schedule's first time after `now`, in the user's zone."""
    latest = latest_slot(schedule, now, zone)
    step = timedelta(days=1 if schedule["every"] == "daily" else 7)
    return datetime.combine(latest.date() + step, _clock(schedule["at"]), zone)


def _next_run(schedule: dict[str, Any], now: datetime, zone: ZoneInfo) -> datetime:
    """The first slot after `now` that will run: after a move to a zone behind, the next slots' dates and times may
    have run in the old zone, and those are skipped."""
    slot = next_slot(schedule, now, zone)
    while _ran(schedule, slot):
        slot = next_slot(schedule, slot, zone)
    return slot


def _timing(body: dict[str, Any]) -> tuple[str, int | None, str]:
    every = body.get("every")
    if every not in EVERY:
        raise store.Invalid(f"`every` is daily or weekly, not {every!r}")
    at = str(body.get("at") or "")
    _clock(at)
    day = body.get("day")
    if every == "daily":
        if day is not None:
            raise store.Invalid("a daily schedule runs every day; leave out `day`")
        return every, None, at
    if day not in DAYS:
        raise store.Invalid(f"a weekly schedule names its `day`, one of {', '.join(DAYS)}, not {day!r}")
    return every, DAYS.index(day), at


def _shown(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime, zone: ZoneInfo) -> dict[str, Any]:
    schedule = dict(row)
    schedule["paused"] = bool(schedule["paused"])
    schedule["day"] = None if schedule["weekday"] is None else DAYS[schedule["weekday"]]
    schedule["next_at"] = None if schedule["paused"] else _stamp(_next_run(schedule, now, zone))
    message = None
    if schedule["last_message_id"] is not None:
        message = conn.execute(
            "SELECT state, detail, session_id FROM messages WHERE id = ?", (schedule["last_message_id"],)
        ).fetchone()
    schedule["last_run"] = None if message is None else {
        "message_id": schedule["last_message_id"], "item_id": schedule["last_item_id"], "state": message["state"],
        "failure": failure_reason(message["detail"]) if message["state"] == "failed" else None,
        "session_id": message["session_id"],
    }
    return schedule


def get(conn: sqlite3.Connection, name: str, now: datetime, zone: ZoneInfo) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM schedules WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise store.NotFound(f"no schedule {name}")
    return _shown(conn, row, now, zone)


def listing(conn: sqlite3.Connection, now: datetime, zone: ZoneInfo) -> list[dict[str, Any]]:
    """Every schedule, by name."""
    return [_shown(conn, row, now, zone) for row in conn.execute("SELECT * FROM schedules ORDER BY name")]


def put(
    conn: sqlite3.Connection, body: dict[str, Any], author: str, checkouts_dir: Path, now: datetime, zone: ZoneInfo
) -> dict[str, Any]:
    """Create or change the schedule with this name. A new time skips to the next slot; pausing stays the user's."""
    name = str(body.get("name") or "")
    if NAME.fullmatch(name) is None:
        raise store.Invalid(f"a schedule's `name` is 1 to 40 of a-z, 0-9 and -, starting with a letter or digit, not {name!r}")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt or len(prompt) > PROMPT_LIMIT:
        raise store.Invalid(f"a schedule needs a `prompt` of at most {PROMPT_LIMIT} characters")
    cwd = str(body.get("cwd") or "")
    if cwd not in store.checkouts(conn, checkouts_dir):
        raise store.Invalid(f"`cwd` {cwd!r} is not a checkout under {checkouts_dir}")
    title = str(body.get("title") or "").strip()
    if not title:
        raise store.Invalid("a schedule needs a `title`; each run's item is titled with it and the run's date")
    try:
        store.check_agent_title({"title": f"{title} {LONGEST_DATE}"}, "agent:schedule")
    except store.Invalid as error:
        raise store.Invalid(f"each run's item is titled \"{title} <d Mon>\", which is too long: {error}") from error
    found = projects.resolve(conn, str(body.get("project") or ""))
    if found is None:
        raise projects.unknown(conn, str(body.get("project") or ""))
    every, weekday, at = _timing(body)
    stamp = db.now_iso()
    with db.transaction(conn):
        held = conn.execute(
            "SELECT every, weekday, at, last_slot, last_zone, provider, model FROM schedules WHERE name = ?", (name,)
        ).fetchone()
        previous = dict(held) if held is not None else {}
        provider = body.get("provider", previous.get("provider"))
        model = body.get("model", previous.get("model"))
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise store.Invalid("a schedule's model must be a non-empty model ID")
        store.start_options(conn, provider, {"model": model})
        timing = {"every": every, "weekday": weekday, "at": at}
        latest = latest_slot(timing, now, zone)
        if held is None:
            conn.execute(
                "INSERT INTO schedules (name, prompt, cwd, every, weekday, at, title, project, author, created_at,"
                " updated_at, last_slot, last_zone, provider, model) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, prompt, cwd, every, weekday, at, title, found, author, stamp, stamp, _stamp(latest), zone.key,
                 provider, model),
            )
        else:
            last_slot, last_zone = held["last_slot"], held["last_zone"]
            if {key: held[key] for key in timing} != timing:
                last_slot, last_zone = _skipped(dict(held), latest, zone)
            conn.execute(
                "UPDATE schedules SET prompt = ?, cwd = ?, every = ?, weekday = ?, at = ?, title = ?, project = ?,"
                " author = ?, updated_at = ?, last_slot = ?, last_zone = ?, provider = ?, model = ? WHERE name = ?",
                (prompt, cwd, every, weekday, at, title, found, author, stamp, last_slot, last_zone, provider, model, name),
            )
    return get(conn, name, now, zone)


def pause(conn: sqlite3.Connection, name: str, paused: bool, now: datetime, zone: ZoneInfo) -> dict[str, Any]:
    """Pause or resume. Resuming skips the slots that passed while paused."""
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM schedules WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise store.NotFound(f"no schedule {name}")
        schedule = dict(row)
        if paused:
            conn.execute("UPDATE schedules SET paused = 1 WHERE name = ?", (name,))
        elif schedule["paused"]:
            conn.execute(
                "UPDATE schedules SET paused = 0, last_slot = ?, last_zone = ? WHERE name = ?",
                (*_skipped(schedule, latest_slot(schedule, now, zone), zone), name),
            )
    return get(conn, name, now, zone)


def remove(conn: sqlite3.Connection, name: str) -> None:
    with db.transaction(conn):
        if conn.execute("DELETE FROM schedules WHERE name = ?", (name,)).rowcount == 0:
            raise store.NotFound(f"no schedule {name}")


def _when_words(schedule: dict[str, Any]) -> str:
    if schedule["every"] == "daily":
        return f"daily at {schedule['at']}"
    return f"{DAYS[schedule['weekday']].capitalize()}s at {schedule['at']}"


def _unanswered_runs(conn: sqlite3.Connection, name: str, new_id: int) -> list[dict[str, Any]]:
    """The schedule's earlier runs still open that the user never wrote or pressed on, and whose step their timer is
    not on, oldest first: a new run takes them in, so unanswered runs pile up as one item."""
    runs = db.rows(conn.execute(
        "SELECT id, title FROM items WHERE key GLOB ? AND id != ? AND archived = 0 AND merged_into IS NULL"
        " AND stage IS NOT 'done' ORDER BY id",
        (f"{store.SCHEDULE_RUN_KEY}{name}-{RUN_KEY_DATE}", new_id),
    ).fetchall())
    if not runs:
        return []
    acted = store.last_user_acts(conn, [run["id"] for run in runs])
    on = store.running_step(conn)
    on_item = None if on is None else store.get_step(conn, on)["item_id"]
    return [run for run in runs if run["id"] not in acted and run["id"] != on_item]


def _taken_in(conn: sqlite3.Connection, run_ids: list[int]) -> list[dict[str, Any]]:
    """The items the given runs had taken in, and those these had taken in, oldest first: an unanswered run's ask
    lives on in the run that took it in, so a later run that takes in that run names them too."""
    marks = ", ".join("?" * len(run_ids))
    return db.rows(conn.execute(
        f"WITH RECURSIVE taken(id) AS (SELECT id FROM items WHERE merged_into IN ({marks})"
        " UNION SELECT i.id FROM items i JOIN taken t ON i.merged_into = t.id)"
        " SELECT id, title FROM items WHERE id IN (SELECT id FROM taken) ORDER BY id",
        run_ids,
    ).fetchall())


def start_run(conn: sqlite3.Connection, name: str, checkouts_dir: Path, now: datetime, zone: ZoneInfo) -> int | None:
    """Queue the run of the schedule's latest slot, unless it ran or was paused meanwhile; returns the message's id."""
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM schedules WHERE name = ?", (name,)).fetchone()
        if row is None or row["paused"]:
            return None
        schedule = dict(row)
        slot = latest_slot(schedule, now, zone)
        if _ran(schedule, slot):
            return None
        # The slot's time is in the key, so a schedule moved to a later time the same day runs on an item of its own.
        item = store.upsert_item(conn, {
            "key": f"{store.SCHEDULE_RUN_KEY}{name}-{slot:%Y-%m-%d-%H%M}",
            "title": f"{schedule['title']} {slot.day} {slot:%b}",
            "project": schedule["project"],
            "recurring": True,
            "summary": f"Started by the scheduled prompt {name} for {slot:%a %d %b %H:%M}",
        }, schedule["author"])
        earlier = _unanswered_runs(conn, name, item["id"])
        taken = _taken_in(conn, [run["id"] for run in earlier]) if earlier else []
        for run in earlier:
            store.merge_item(conn, run["id"], item["id"], (
                f"{user_name()} never answered the earlier run {run['title']}, so this run took it in."
            ), schedule["author"])
        text = (
            f"Scheduled prompt {name}, which runs {_when_words(schedule)} {user_name()}'s time, for"
            f" {slot:%a %d %b %Y %H:%M}. It was set with `cockpit schedule put`.\n\n"
        )
        if earlier:
            text += (
                f"{user_name()} never answered the earlier runs "
                + ", ".join(f"{run['title']} (item {run['id']})" for run in earlier)
                + ", so they were merged into this run's item and their open cards withdrawn."
            )
            if taken:
                text += (
                    " They had taken in "
                    + ", ".join(f"{run['title']} (item {run['id']})" for run in taken)
                    + ", which this run's item now holds too."
                )
            text += " This run's card also covers what they still ask that this run has not settled.\n\n"
        text += schedule["prompt"]
        message = store.create_message(
            conn, schedule["author"], text,
            {"item_id": item["id"], "new_cwd": schedule["cwd"],
             "provider": schedule["provider"], "model": schedule["model"]},
            checkouts_dir,
        )
        conn.execute(
            "UPDATE schedules SET last_slot = ?, last_zone = ?, last_message_id = ?, last_item_id = ?, error = NULL"
            " WHERE name = ?",
            (_stamp(slot), zone.key, message["id"], item["id"], name),
        )
    return message["id"]


def due(conn: sqlite3.Connection, now: datetime, zone: ZoneInfo) -> list[str]:
    """The names of the schedules whose latest slot has not run."""
    return [
        row["name"] for row in conn.execute("SELECT * FROM schedules WHERE paused = 0 ORDER BY name")
        if not _ran(dict(row), latest_slot(dict(row), now, zone))
    ]


def check_once(conn: sqlite3.Connection, checkouts_dir: Path, now: datetime, zone: ZoneInfo) -> list[int]:
    """Queue every due run; returns the messages to deliver. A run that fails keeps its error on the schedule."""
    sent = []
    for name in due(conn, now, zone):
        try:
            message_id = start_run(conn, name, checkouts_dir, now, zone)
        except Exception as exc:  # noqa: BLE001 - logged below once per new error, as the schedule keeps it
            error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, store.Invalid | store.NotFound) else str(exc)
            # Saving the error can fail too, as on a locked database; the runs already started still go out.
            try:
                held = conn.execute("SELECT error FROM schedules WHERE name = ?", (name,)).fetchone()
                if held is not None and held["error"] != error:
                    log.error("starting the scheduled prompt %s failed: %s", name, error, exc_info=exc)
                    with db.transaction(conn):
                        conn.execute("UPDATE schedules SET error = ? WHERE name = ?", (error, name))
            except Exception:
                log.exception("saving why the scheduled prompt %s failed to start failed: %s", name, error)
            continue
        if message_id is not None:
            sent.append(message_id)
    return sent


def warnings(conn: sqlite3.Connection) -> list[str]:
    """A warning on the page for each schedule whose run could not start."""
    return [
        f"The scheduled prompt {row['name']} could not start its run: {row['error']}"
        for row in conn.execute("SELECT name, error FROM schedules WHERE error IS NOT NULL AND paused = 0 ORDER BY name")
    ]
