"""An item's history: each thing the user asked or did, what came back, and how the time between went
(SPEC VIEW-10, VIEW-13, history.py)."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cockpit import config, db, history, store
from tests.conftest import SESSION_A, SESSION_B, World
from tests.test_api import put_item, put_step

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
LONG = "Plan a Weekend list in Tasks with shopping, reading, errands and reminders, " * 3


def connect(world: World) -> sqlite3.Connection:
    return db.connect(world.db_path)


def versions(conn: sqlite3.Connection, step_id: int) -> list[dict[str, Any]]:
    return db.rows(conn.execute("SELECT * FROM step_versions WHERE step_id = ? ORDER BY id", (step_id,)).fetchall())


def test_a_put_that_changes_the_text_keeps_a_version_and_a_score_change_does_not(world: World) -> None:
    put_item(world)
    step = put_step(world)["step"]
    put_step(world, score=80)
    put_step(world, ask="Approve PR 10 now", details=[{"title": "Checks", "body": "CI green"}])
    conn = connect(world)
    kept = versions(conn, step["id"])
    assert [version["ask"] for version in kept] == ["Approve PR 10", "Approve PR 10 now"]
    assert kept[1]["details"] == [{"title": "Checks", "body": "CI green"}]
    assert kept[1]["actor"] == "agent:sweep"


def test_a_put_that_changes_only_the_reply_hint_keeps_a_version(world: World) -> None:
    put_item(world)
    step = put_step(world, reply_hint="Say yes or no")["step"]
    put_step(world, reply_hint="Say which PR to merge")
    kept = versions(connect(world), step["id"])
    assert [version["reply_hint"] for version in kept] == ["Say yes or no", "Say which PR to merge"]


def test_a_put_that_changes_only_the_core_links_keeps_a_version(world: World) -> None:
    put_item(world)
    step = put_step(world)["step"]
    core = [{"label": "Merge app#10", "url": "https://github.com/example-org/app/pull/10"}]
    put_step(world, core_links=core)
    kept = versions(connect(world), step["id"])
    assert [version["core_links"] for version in kept] == [[], core]


def backdate(conn: sqlite3.Connection, step_id: int, at: str) -> None:
    """The step was put, as its first version, at `at`."""
    conn.execute("UPDATE step_versions SET at = ? WHERE step_id = ?", (at, step_id))
    conn.execute("UPDATE steps SET created_at = ? WHERE id = ?", (at, step_id))


def turn(at: str, ms: int) -> dict[str, Any]:
    return {"type": "system", "subtype": "turn_duration", "durationMs": ms, "timestamp": at, "sessionId": SESSION_A}


def reply(at: str, text: str, message_id: str) -> dict[str, Any]:
    return {
        "type": "assistant", "timestamp": at, "isSidechain": False,
        "message": {"id": message_id, "role": "assistant", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": text}]},
    }


def transcript(folder: Path, *entries: dict[str, Any]) -> Path:
    project = folder / "-home-sam-dev-app"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{SESSION_A}.jsonl"
    with path.open("a") as handle:
        handle.write("".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in entries))
    return path


def test_turns_are_read_once_each_with_the_reply_that_ended_them(world: World, transcripts: Path) -> None:
    conn = connect(world)
    path = transcript(
        transcripts,
        reply("2026-01-15T10:00:00.000Z", "Created the Weekend list.", "m1"),
        turn("2026-01-15T10:00:01.000Z", 61_000),
        reply("2026-01-15T10:05:00.000Z", "Still working", "m2"),
    )
    assert history.read_turns(conn, SESSION_A, path) == 1
    transcript(transcripts, turn("2026-01-15T10:05:02.000Z", 2_000))
    assert history.read_turns(conn, SESSION_A, path) == 1
    assert history.read_turns(conn, SESSION_A, path) == 0
    turns = db.rows(conn.execute("SELECT started_at, ended_at, reply FROM session_turns ORDER BY id").fetchall())
    assert turns == [
        {"started_at": "2026-01-15T09:59:00Z", "ended_at": "2026-01-15T10:00:01Z", "reply": "Created the Weekend list."},
        {"started_at": "2026-01-15T10:05:00Z", "ended_at": "2026-01-15T10:05:02Z", "reply": "Still working"},
    ]


def test_a_read_resumes_at_the_reply_waiting_for_its_turn_or_else_after_the_last_whole_line(
    world: World, transcripts: Path
) -> None:
    conn = connect(world)

    def offset() -> int:
        return conn.execute("SELECT offset FROM transcript_reads").fetchone()[0]

    tool_call = {"type": "assistant", "isSidechain": False,
                 "message": {"id": "m0", "role": "assistant", "stop_reason": "tool_use", "content": []}}
    path = transcript(transcripts, tool_call, tool_call)
    history.read_turns(conn, SESSION_A, path)
    assert offset() == path.stat().st_size
    reply_at = path.stat().st_size
    transcript(transcripts, reply("2026-01-15T10:00:00.000Z", "Part one", "m1"),
               reply("2026-01-15T10:00:00.000Z", "Part two", "m1"))
    with path.open("a") as handle:
        handle.write('{"type":"system"')
    assert history.read_turns(conn, SESSION_A, path) == 0
    assert offset() == reply_at
    with path.open("a") as handle:
        handle.write("}\n")
    transcript(transcripts, turn("2026-01-15T10:00:01.000Z", 1_000))
    assert history.read_turns(conn, SESSION_A, path) == 1
    assert offset() == path.stat().st_size
    assert conn.execute("SELECT reply FROM session_turns").fetchone()[0] == "Part one\n\nPart two"


def test_a_reply_past_the_limit_says_where_it_was_cut(world: World, transcripts: Path) -> None:
    conn = connect(world)
    path = transcript(transcripts, reply("2026-01-15T10:00:00.000Z", "a" * (history.REPLY_CHARS + 5), "m1"),
                      turn("2026-01-15T10:00:01.000Z", 1_000))
    assert history.read_turns(conn, SESSION_A, path) == 1
    kept = conn.execute("SELECT reply FROM session_turns").fetchone()[0]
    assert kept == "a" * history.REPLY_CHARS + "\n\n[Cut at 20,000 characters; the rest is in the session.]"


def test_turns_are_read_for_sessions_tied_to_an_item_and_no_others(world: World, transcripts: Path) -> None:
    by_message, loose_message, unrelated = (f"{n}3333333-3333-4333-8333-333333333333" for n in "345")
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    conn.execute("UPDATE steps SET session_id = ? WHERE id = ?", (SESSION_B, step["id"]))
    for item_id, session_id in ((item["id"], by_message), (None, loose_message)):
        conn.execute(
            "INSERT INTO messages (author, item_id, session_id, text, state, created_at)"
            " VALUES ('user', ?, ?, 'Go on', 'sent', '2026-01-15T09:00:00Z')",
            (item_id, session_id),
        )
    for session_id in (SESSION_A, SESSION_B, by_message, loose_message, unrelated):
        path = transcripts / "-home-sam-dev-app" / f"{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in (
            reply("2026-01-15T10:00:00.000Z", f"Done in {session_id[0]}", "m1"),
            turn("2026-01-15T10:00:01.000Z", 1_000),
        )))

    assert history.read_all_turns(conn) == 3
    read = {record["session_id"] for record in conn.execute("SELECT session_id FROM session_turns")}
    assert read == {SESSION_A, SESSION_B, by_message}
    assert history.read_all_turns(conn) == 0


def message(conn: sqlite3.Connection, item_id: int, step_id: int | None, text: str, at: str) -> int:
    return conn.execute(
        "INSERT INTO messages (author, item_id, session_id, step_id, text, state, created_at, sent_at)"
        " VALUES ('user', ?, ?, ?, ?, 'sent', ?, ?)",
        (item_id, SESSION_A, step_id, text, at, at),
    ).lastrowid


def test_each_action_pairs_with_the_rewrite_of_its_step_or_else_the_agents_reply(world: World, transcripts: Path) -> None:
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], LONG, "2026-01-15T09:00:00Z")
    conn.execute(
        "INSERT INTO step_versions (step_id, at, actor, ask, why, body, details, draft, answers, command, permission)"
        " VALUES (?, '2026-01-15T09:20:00Z', 'agent:sweep', 'Choose the first reminder', 'Four tasks are ready', ?, '[]',"
        " '', '[]', 'null', 'null')",
        (step["id"], "**What changes.** " + "Each task has a title and a reminder. " * 4),
    )
    message(conn, item["id"], step["id"], "Start with shopping", "2026-01-15T10:00:00Z")
    path = transcript(
        transcripts,
        reply("2026-01-15T09:10:00.000Z", "Added four tasks.", "m1"),
        turn("2026-01-15T09:10:00.000Z", 600_000),
        reply("2026-01-15T10:30:00.000Z", "Started on it; a step follows.", "m2"),
        turn("2026-01-15T10:30:05.000Z", 300_000),
    )
    history.read_turns(conn, SESSION_A, path)

    found = history.item_history(conn, item["id"], NOW, set())
    first, second = found["entries"]
    assert first["you"] == {"kind": "message", "text": LONG}
    assert first["answer"]["kind"] == "step"
    assert first["answer"]["text"] == "Choose the first reminder"
    assert second["answer"] == {
        "kind": "reply", "at": "2026-01-15T10:30:05Z", "session_id": SESSION_A,
        "text": "Started on it; a step follows.", "text_html": "Started on it; a step follows.", "summary": None,
    }
    # From the first message to the second: the agent's turn, then the rewritten step waits on the user.
    assert first["after"]["time"]["seconds"] == {"you": 0, "agent": 600, "waiting_on_you": 2400, "waiting": 600}
    # The long step waits for a summary; the short texts show whole, and the user's message always shows in its own
    # words.
    waiting = [record["ref"] for record in conn.execute("SELECT ref FROM summaries WHERE ref NOT LIKE 'story:%' ORDER BY ref")]
    assert waiting == ["version:2"]

    def ask(kind: str, text: str) -> str:
        if kind == "story":
            return "Summary: Four tasks set up.\n2026-01-15 09:00: You asked for four tasks"
        return f"{kind}: {text[:20]}"

    while history.summarize_next(conn, ask) is not None:
        pass
    again = history.item_history(conn, item["id"], NOW, set())
    assert again["entries"][0]["you"] == {"kind": "message", "text": LONG}
    assert again["entries"][0]["answer"]["summary"] == "version: Choose the first rem"


def test_the_users_message_shows_in_their_own_words(world: World) -> None:
    # The user wants their actual message, not an AI summary; a started idea keeps the sweeper's
    # attribution too.
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    for at, text in (("2026-01-15T09:00:00Z", LONG), ("2026-01-15T10:00:00Z", history.STARTED_IDEA + LONG)):
        message(conn, item["id"], step["id"], text, at)
    entries = history.item_history(conn, item["id"], NOW, set())["entries"]
    assert [entry["you"] for entry in entries] == [{"kind": "message", "text": LONG},
                                                   {"kind": "message", "text": history.STARTED_IDEA + LONG}]
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE ref LIKE 'message:%'").fetchone()[0] == 0


def test_a_press_with_nothing_back_but_a_closure_folds_into_the_entry_before_it(world: World) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    conn.execute(
        "INSERT INTO events (at, actor, kind, item_id, step_id) VALUES ('2026-01-15T10:00:00Z', 'user', 'step.ran', ?, ?)",
        (item["id"], step["id"]),
    )
    conn.execute(
        "INSERT INTO closures (kind, ref_id, item_id, action, closed_by, closed_at, note)"
        " VALUES ('step', ?, ?, 'done', 'agent:sweep', '2026-01-15T10:05:00Z', 'posted in the thread')",
        (step["id"], item["id"]),
    )
    found = history.item_history(conn, item["id"], NOW, set())
    (entry,) = found["entries"]
    assert entry["you"]["text"] == "Why is this needed?"
    assert entry["notes"] == ["Then you ran the step's command, and the step closed as done: posted in the thread"]
    # The entry's time runs on to now, through the press: one stretch of waiting, then the wait on the user.
    time = entry["after"]["time"]
    assert (time["from"], time["to"]) == ("2026-01-15T09:00:00Z", "2026-01-15T12:00:00Z")
    assert time["seconds"] == {"you": 0, "agent": 0, "waiting_on_you": 6900, "waiting": 3900}
    assert [segment[2] for segment in time["segments"]] == ["waiting", "waiting_on_you"]
    # The press keeps its time and step, for the card's current exchange and the story's input.
    assert entry["folded"] == [{"at": "2026-01-15T10:00:00Z", "step_id": step["id"], "note": entry["notes"][0]}]
    steps = {step["id"]: db.rows(conn.execute("SELECT * FROM steps WHERE id = ?", (step["id"],)).fetchall())[0]}
    told = history.story_text(conn, store.get_item(conn, item["id"]), None, found["entries"], steps)
    assert "2026-01-15 10:00 UTC: " in told and "ran the step's command, and the step closed as done" in told
    # A step put up after the closure does not answer the press: the closure came back first. The pressed step is
    # closed for that put, as the closure says, since a task shows one card at a time (SPEC NEXT-55).
    conn.execute("UPDATE steps SET status = 'done', closed_at = '2026-01-15T10:05:00Z' WHERE id = ?", (step["id"],))
    later = put_step(world, need="complete", ask="Is this task done?")["step"]
    conn.execute("UPDATE step_versions SET at = '2026-01-15T11:00:00Z' WHERE step_id = ?", (later["id"],))
    (entry,) = history.item_history(conn, item["id"], NOW, set())["entries"]
    assert entry["notes"] == ["Then you ran the step's command, and the step closed as done: posted in the thread"]
    conn.execute("DELETE FROM steps WHERE id = ?", (later["id"],))
    conn.execute("UPDATE steps SET status = 'open', closed_at = NULL WHERE id = ?", (step["id"],))
    # A new version of the pressed step itself after the closure (reopened and rewritten) is the press's answer.
    conn.execute(
        "INSERT INTO step_versions (step_id, at, actor, ask, why, body, details, draft, answers, command, permission)"
        " SELECT step_id, '2026-01-15T10:30:00Z', actor, 'Review the failure', why, body, details, draft, answers,"
        " command, permission FROM step_versions WHERE step_id = ?",
        (step["id"],),
    )
    pressed = history.item_history(conn, item["id"], NOW, set())["entries"]
    assert [(entry["you"]["kind"], entry["answer"]["kind"]) for entry in pressed] == [("message", "none"), ("ran", "step")]
    conn.execute("DELETE FROM step_versions WHERE at = '2026-01-15T10:30:00Z'")
    # A press the agent has yet to answer stays an entry of its own.
    conn.execute("DELETE FROM closures")
    assert [entry["you"]["kind"] for entry in history.item_history(conn, item["id"], NOW, set())["entries"]] == [
        "message", "ran"]


@pytest.mark.parametrize(("action", "description", "folded_description"), [
    ("done", "Marked the step done", "Then you marked the step done"),
    ("dismiss", "Dismissed the step", "Then you dismissed the step"),
])
def test_the_user_s_done_and_dismiss_are_actions_in_the_history(
    world: World, action: str, description: str, folded_description: str
) -> None:
    """The user's closes are events (store.step_action records closures only for agents). A close waits for no
    answer: with nothing back it folds into the entry before it."""
    item = put_item(world)
    step = put_step(world)["step"]
    assert world.client.post(f"/api/steps/{step['id']}/{action}", json={}, headers=world.user()).status_code == 200
    (entry,) = history.item_history(connect(world), item["id"], datetime.now(UTC), set())["entries"]
    assert (entry["you"]["kind"], entry["you"]["text"], entry["step_id"]) == ("closed", description, step["id"])
    assert entry["answer"]["kind"] == "none"
    conn = connect(world)
    message(conn, item["id"], step["id"], "Is this still needed?", "2026-01-15T09:00:00Z")
    (entry,) = history.item_history(conn, item["id"], datetime.now(UTC), set())["entries"]
    assert entry["you"]["text"] == "Is this still needed?"
    assert [press["step_id"] for press in entry["folded"]] == [step["id"]]
    assert entry["notes"] == [folded_description]
    assert [press["note"] for press in entry["folded"]] == [folded_description]


def test_a_run_is_answered_only_by_the_session_it_went_to(world: World) -> None:
    item = put_item(world, sessions=[SESSION_A, SESSION_B])
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    conn.execute(
        "INSERT INTO messages (author, item_id, session_id, step_id, text, state, created_at, sent_at, hands_off)"
        " VALUES ('cockpit', ?, ?, ?, 'Ran it', 'sent', '2026-01-15T09:00:00Z', '2026-01-15T09:00:01Z', 1)",
        (item["id"], SESSION_A, step["id"]),
    )
    conn.execute(
        "INSERT INTO events (at, actor, kind, item_id, step_id) VALUES ('2026-01-15T09:00:00Z', 'user', 'step.ran', ?, ?)",
        (item["id"], step["id"]),
    )
    for session_id, ended, text in ((SESSION_B, "10:00", "Other work done."), (SESSION_A, "10:30", "The run passed.")):
        conn.execute(
            "INSERT INTO session_turns (session_id, started_at, ended_at, reply) VALUES (?, ?, ?, ?)",
            (session_id, "2026-01-15T09:00:05Z", f"2026-01-15T{ended}:00Z", text),
        )
    (entry,) = history.item_history(conn, item["id"], NOW, set())["entries"]
    assert (entry["you"]["kind"], entry["answer"]["session_id"], entry["answer"]["text"]) == (
        "ran", SESSION_A, "The run passed."
    )


def test_a_codex_turn_stamped_to_the_millisecond_reads_as_whole_seconds(world: World) -> None:
    """A Codex turn's ended_at has milliseconds (codex_agent.py); the history compares times as text in whole
    seconds, so it reads the turn as ending in its second, as a turn stamped without them does."""
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Is it merged?", "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "And deployed?", "2026-01-15T10:00:00Z")
    turn = conn.execute(
        "INSERT INTO session_turns (session_id, started_at, ended_at, reply) VALUES (?, ?, ?, ?)",
        (SESSION_A, "2026-01-15T09:00:00Z", "2026-01-15T10:00:00.500Z", "Merged."),
    ).lastrowid
    stamped = history.item_history(conn, item["id"], NOW, set())["entries"]
    conn.execute("UPDATE session_turns SET ended_at = '2026-01-15T10:00:00Z' WHERE id = ?", (turn,))
    assert stamped == history.item_history(conn, item["id"], NOW, set())["entries"]
    assert stamped[0]["answer"]["at"] == "2026-01-15T10:00:00Z"


def test_the_wait_on_the_user_ends_when_an_agent_closes_the_item_s_last_step(world: World) -> None:
    """SPEC VIEW-13: with no step open, the item waits on no one in the user's queue."""
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Is it merged?", "2026-01-15T09:00:00Z")
    conn.execute(
        "UPDATE steps SET status = 'done', closed_at = '2026-01-15T10:00:00Z' WHERE id = ?", (step["id"],)
    )
    conn.execute(
        "INSERT INTO closures (kind, ref_id, item_id, action, closed_by, closed_at, note)"
        " VALUES ('step', ?, ?, 'done', 'agent:sweep', '2026-01-15T10:00:00Z', 'merged')",
        (step["id"], item["id"]),
    )
    (entry,) = history.item_history(conn, item["id"], NOW, set())["entries"]
    assert entry["answer"]["kind"] == "closed"
    assert entry["after"]["time"]["seconds"] == {"you": 0, "agent": 0, "waiting_on_you": 0, "waiting": 10800}


def test_an_item_with_an_open_step_and_an_earlier_exchange_gets_its_story_kept_until_a_newer_one_is_written(
    world: World,
) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    # One exchange: nothing before it to tell, so no story.
    assert history.item_history(conn, item["id"], NOW, set())["story"] is None

    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    found = history.item_history(conn, item["id"], NOW, set())
    assert found["story"] == {"summary": None, "lines": None, "made_at": None, "current": False, "failed": None}
    asked = conn.execute("SELECT text FROM summaries WHERE ref LIKE 'story:%'").fetchone()["text"]
    assert "Task: PR 10" in asked and "Why is this needed?" in asked and "Merge it" in asked

    stories: list[str] = []

    def ask(kind: str, text: str) -> str:
        stories.append(kind)
        return f"Summary: Task {len(stories)} so far.\n2026-01-15 09:00: You asked why\n2026-01-15 10:00 UTC: Story {len(stories)}"

    while history.summarize_next(conn, ask) is not None:
        pass
    written = history.item_history(conn, item["id"], NOW, set())["story"]
    assert written["summary"] == "Task 1 so far."
    assert written["lines"] == [
        {"at": "2026-01-15T09:00:00Z", "text": "You asked why"}, {"at": "2026-01-15T10:00:00Z", "text": "Story 1"}]

    # The history changes twice before Claude gets to it: the last story shows meanwhile, and only the newest
    # history waits for a new one.
    message(conn, item["id"], step["id"], "Also the tests", "2026-01-15T11:00:00Z")
    history.item_history(conn, item["id"], NOW, set())
    message(conn, item["id"], step["id"], "And the docs", "2026-01-15T11:30:00Z")
    again = history.item_history(conn, item["id"], NOW, set())["story"]
    assert (again["lines"][-1]["text"], again["current"]) == ("Story 1", False)
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE ref LIKE 'story:%' AND summary IS NULL").fetchone()[0] == 1
    while history.summarize_next(conn, ask) is not None:
        pass
    assert history.item_history(conn, item["id"], NOW, set())["story"]["lines"][-1]["text"] == "Story 2"
    assert stories == ["story", "story"]

    # Once its last step closes, the item row shows the last story as it is, and Claude writes no new one. A story
    # still waiting when the step closes is dropped.
    message(conn, item["id"], step["id"], "Thanks", "2026-01-15T12:00:00Z")
    history.item_history(conn, item["id"], NOW, set())
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE ref LIKE 'story:%' AND summary IS NULL").fetchone()[0] == 1
    conn.execute("UPDATE steps SET status = 'done' WHERE id = ?", (step["id"],))
    closed = history.item_history(conn, item["id"], NOW, set())["story"]
    assert (closed["lines"][-1]["text"], closed["current"], closed["failed"]) == ("Story 2", True, None)
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE ref LIKE 'story:%' AND summary IS NULL").fetchone()[0] == 0

    # An item that never had a story while it had a step gets none.
    other = put_item(world, key="session:other", title="PR 20")
    later = put_step(world, item_key="session:other")["step"]
    message(conn, other["id"], later["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    message(conn, other["id"], later["id"], "Merge it", "2026-01-15T10:00:00Z")
    conn.execute("UPDATE steps SET status = 'done' WHERE id = ?", (later["id"],))
    assert history.item_history(conn, other["id"], NOW, set())["story"] is None
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE ref LIKE ?", (f"story:{other['id']}:%",)).fetchone()[0] == 0


def test_the_rebuild_after_a_start_finds_stories_through_the_index_and_reads_the_mentions_once(world: World) -> None:
    conn = connect(world)
    for number, status in ((10, "open"), (20, "done")):
        item = put_item(world, key=f"session:{number}", title=f"PR {number}")
        step = put_step(world, item_key=f"session:{number}")["step"]
        backdate(conn, step["id"], "2026-01-15T08:00:00Z")
        message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
        message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
        conn.execute("UPDATE steps SET status = ? WHERE id = ?", (status, step["id"]))
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    assert history.backfill(conn, NOW) == 2
    conn.set_trace_callback(None)

    assert statements.count("SELECT id, title, project FROM items") == 1
    # Four statements look an item's stories up by prefix: two for an item with an open step, two for one without.
    lookups = [statement for statement in statements if "'story:" in statement and "*'" in statement]
    assert len(lookups) == 4
    for statement in lookups:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
        assert not any(line.startswith("SCAN") for line in plan), (statement, plan)


def test_an_install_without_claude_asks_for_no_story_or_summary(world: World, monkeypatch) -> None:
    # on a Codex-only install nothing writes them, so the card waited on "Writing the history…" for ever.
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, providers=("codex",)))
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Why is this needed? " * 40, "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    found = history.item_history(conn, item["id"], NOW, set())
    assert found["story"] is None
    assert conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0] == 0


STORY = [
    "Summary: You reviewed the work.",
    "2026-01-15 09:00: You asked why it was needed.",
    "2026-01-15 10:00: You asked to merge it.",
]


@pytest.mark.parametrize(("reply", "note"), [
    (["Let me fix: times must be copied exactly.", *STORY], "Let me fix: times must be copied exactly."),
    ([STORY[0], "Let me fix: times must be copied exactly.", *STORY[1:]], "Let me fix: times must be copied exactly."),
    (["Summary: You reviewed it.", "2025-01-15 09:00: You asked why it was needed.", "Wait — must copy times exactly.",
      *STORY], "Wait — must copy times exactly."),
    (["Summary: You reviewed it.", "Wait, times must be copied from input. Fix:", *STORY],
     "Wait, times must be copied from input. Fix:"),
    ([*STORY[:2], "2026-01-15 10:30: You asked to merge it.", "Correction — using times from the input:", *STORY],
     "Correction — using times from the input:"),
    ([*STORY[:2], "Wait — must copy times exactly.", STORY[0], "Correction — using times from the input:", *STORY[1:]],
     "Wait — must copy times exactly. | Correction — using times from the input:"),
    ([STORY[0], "Wait, times must be copied.", "Fix:", *STORY[1:]], "Wait, times must be copied. | Fix:"),
])
def test_a_story_the_model_corrects_is_kept_on_the_first_try(
    world: World, reply: list[str], note: str, caplog,
) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    history.item_history(conn, item["id"], NOW, set())
    calls = []

    def ask(kind: str, text: str) -> str:
        calls.append(kind)
        return "\n".join(reply)

    with caplog.at_level("INFO", logger="cockpit.history"):
        ref = history.summarize_next(conn, ask)
    assert calls == ["story"]
    record = conn.execute("SELECT summary, failed FROM summaries WHERE ref = ?", (ref,)).fetchone()
    assert (record["summary"], record["failed"]) == ("\n".join(STORY), None)
    assert f"after dropping the model's correction notes: {note}" in caplog.text
    story = history.item_history(conn, item["id"], NOW, set())["story"]
    assert story["summary"] == "You reviewed the work."
    assert [line["at"] for line in story["lines"]] == ["2026-01-15T09:00:00Z", "2026-01-15T10:00:00Z"]


def test_a_story_time_without_its_colon_is_kept(world: World) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    history.item_history(conn, item["id"], NOW, set())
    reply = (
        "Summary: You reviewed the work.\n2026-01-15 09:00: You asked why it was needed.\n"
        "2026-01-15 1000: You asked to merge it."
    )

    assert history.summarize_next(conn, lambda kind, text: reply) is not None
    story = history.item_history(conn, item["id"], NOW, set())["story"]
    assert story["lines"] == [
        {"at": "2026-01-15T09:00:00Z", "text": "You asked why it was needed."},
        {"at": "2026-01-15T10:00:00Z", "text": "You asked to merge it."},
    ]


@pytest.mark.parametrize(("reply", "error"), [
    ("15 Jan: You asked why it is needed.\n2026-01-15 10:00: You asked to merge it.",
     "a line of the story has no time first: 15 Jan"),
    ("Summary: You reviewed the work.\n2026-01-15 09:00: You asked why it was needed.\n"
     "Let me fix: times must be copied exactly.", "a line of the story has no time first: Let me fix"),
    ("Summary: You reviewed the work.\n2026-01-15 09:00: You asked why it was needed.\n"
     "Wait, I must copy times exactly.\n2026-01-15 10:00: You asked to merge it.",
     "a line of the story has no time first: Wait, I must copy"),
    ("Summary: You reviewed the work.\n15 Jan 09:00: You asked why it was needed.\n"
     "2026-01-15 10:00: You asked to merge it.", "a line of the story has no time first: 15 Jan 09:00"),
    ("Summary: You reviewed the work.\n2026-01-15 09:00: You asked why it was needed.\n"
     "15 Jan 10:00: You asked to merge it.\nSummary: You reviewed it.\n2026-01-15 10:00: You asked to merge it.",
     "a line of the story has no time first: 15 Jan 10:00"),
    ("Summary: You reviewed the work.\nYou asked why it was needed.\nCorrection — using times from the input:\n"
     "2026-01-15 10:00: You asked to merge it.", "a line of the story has no time first: You asked why"),
    ("Summary: You reviewed the work.\n2026-01-15 0960: You asked why it was needed.\n"
     "2026-01-15 10:00: You asked to merge it.", "a line of the story has no time first: 2026-01-15 0960"),
    ("Summary: You reviewed the work.\n2026-01-15 900: You asked why it was needed.\n"
     "2026-01-15 10:00: You asked to merge it.", "a line of the story has no time first: 2026-01-15 900"),
    ("Summary: You reviewed the work.\nSummary: You reviewed it again.\n2026-01-15 10:00: You asked to merge it.",
     "the story has more than one summary line"),
])
def test_a_story_with_an_untimed_entry_is_not_kept(world: World, reply: str, error: str) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    history.item_history(conn, item["id"], NOW, set())

    def paragraph(kind: str, text: str) -> str:
        return reply

    with pytest.raises(history.SummaryError):
        while history.summarize_next(conn, paragraph) is not None:
            pass
    story = history.item_history(conn, item["id"], NOW, set())["story"]
    assert story["lines"] is None
    assert story["failed"].startswith(error)


def test_a_story_without_its_summary_line_first_is_not_kept(world: World) -> None:
    item = put_item(world)
    step = put_step(world)["step"]
    conn = connect(world)
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T10:00:00Z")
    history.item_history(conn, item["id"], NOW, set())

    def lines_only(kind: str, text: str) -> str:
        return "2026-01-15 09:00: You asked why it is needed.\n2026-01-15 10:00: You asked to merge it."

    with pytest.raises(history.SummaryError):
        while history.summarize_next(conn, lines_only) is not None:
            pass
    story = history.item_history(conn, item["id"], NOW, set())["story"]
    assert (story["summary"], story["lines"]) == (None, None)
    assert story["failed"].startswith("the story has no summary line first")


def test_a_failed_summary_keeps_its_error_until_the_retry_wait_has_passed_since_its_last_try(
    world: World, monkeypatch
) -> None:
    item = put_item(world)
    step = put_step(world, body=LONG)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T09:30:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T09:00:00Z")
    history.item_history(conn, item["id"], NOW, set())
    now = NOW
    monkeypatch.setattr(db, "now_iso", lambda: now.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def broken(kind: str, text: str) -> str:
        raise history.SummaryError("claude exited with 1")

    with pytest.raises(history.SummaryError, match="claude exited with 1"):
        history.summarize_next(conn, broken)
    record = conn.execute("SELECT summary, failed FROM summaries").fetchone()
    assert (record["summary"], record["failed"]) == (None, "claude exited with 1")

    now = NOW + history.RETRY - timedelta(seconds=1)
    history.item_history(conn, item["id"], now, set())
    assert history.summarize_next(conn, broken) is None

    now = NOW + history.RETRY
    history.item_history(conn, item["id"], now, set())
    assert history.summarize_next(conn, lambda kind, text: "Plans a Weekend list in Tasks") is not None
    record = conn.execute("SELECT summary, failed FROM summaries").fetchone()
    assert (record["summary"], record["failed"]) == ("Plans a Weekend list in Tasks", None)


def test_a_failed_summary_ends_the_pass_and_the_other_texts_wait_for_the_next(world: World, caplog) -> None:
    # During an outage each pass spends its tries on one text, not on every text that waits.
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    history.goals_summary(conn, ["finish list sharing", "reminder settings and reviews"])
    asked: list[str] = []

    def out_of_usage(account: config.Account, kind: str, text: str) -> str:
        asked.append(text)
        raise history.SummaryError("both accounts are at their limit")

    # The pass ends without raising, so the server loop adds no second error for the same failure.
    with caplog.at_level("WARNING"):
        assert history.summarize_waiting(conn, lambda: config.ACCOUNTS[0], out_of_usage, None, lambda: NOW) is None
    assert len(asked) == history.ATTEMPTS
    # Only the last failed try is an error, which the page lists.
    assert [record.levelname for record in caplog.records] == ["WARNING"] * (history.ATTEMPTS - 1) + ["ERROR"]
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE summary IS NULL AND failed IS NULL").fetchone()[0] == 1


def test_a_failed_try_the_next_recovers_only_warns(world: World, caplog) -> None:
    # The page lists every error, so a lone timeout the retry recovers stays off it.
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    replies = iter([history.SummaryError("claude gave no answer within 120 seconds"), "list sharing"])

    def flaky(kind: str, text: str) -> str:
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with caplog.at_level("WARNING", logger="cockpit.history"):
        assert history.summarize_next(conn, flaky) is not None
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert conn.execute("SELECT summary FROM summaries").fetchone()[0] == "list sharing"


def test_the_time_between_counts_each_moment_once_strongest_first() -> None:
    split = history.time_split(
        {
            "you": [("2026-01-15T10:10:00Z", "2026-01-15T10:20:00Z")],
            "agent": [("2026-01-15T10:00:00Z", "2026-01-15T10:15:00Z"), ("2026-01-15T10:14:00Z", "2026-01-15T10:30:00Z")],
            "waiting_on_you": [("2026-01-15T10:30:00Z", "2026-01-15T11:00:00Z")],
        },
        "2026-01-15T10:05:00Z",
        "2026-01-15T11:30:00Z",
    )
    assert [segment[2] for segment in split["segments"]] == ["agent", "you", "agent", "waiting_on_you", "waiting"]
    assert split["seconds"] == {"you": 600, "agent": 900, "waiting_on_you": 1800, "waiting": 1800}


def test_the_page_reads_an_items_history_and_a_missing_item_is_404(world: World) -> None:
    item = put_item(world)
    put_step(world)
    response = world.client.get(f"/api/items/{item['id']}/history")
    assert response.status_code == 200, response.text
    assert response.json()["entries"] == []
    assert world.client.get("/api/items/999/history").status_code == 404


def test_the_backfill_leaves_the_database_free_for_other_writers_while_it_assembles(
    world: World, monkeypatch: Any
) -> None:
    # A transaction around each item's assembly held the write lock for the whole backfill, one item after another,
    # so the other workers' writes waited past the busy timeout at every start.
    item = put_item(world)
    step = put_step(world, body=LONG)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T09:30:00Z")
    message(conn, item["id"], step["id"], "Merge it", "2026-01-15T09:00:00Z")
    assembled = history._assembled
    writes: list[int] = []

    def assemble_and_write_beside(conn: sqlite3.Connection, item_id: int, *rest: Any) -> Any:
        found = assembled(conn, item_id, *rest)
        other = sqlite3.connect(world.db_path, timeout=0, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        other.execute("COMMIT")
        other.close()
        writes.append(item_id)
        return found

    monkeypatch.setattr(history, "_assembled", assemble_and_write_beside)
    assert history.backfill(conn, NOW) == 1
    assert writes == [item["id"]]
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE summary IS NULL").fetchone()[0] == 1


def test_a_message_waiting_for_its_session_shows_at_once_and_leaves_the_turn_under_way_to_the_one_before(
    world: World, transcripts: Path
) -> None:
    """the user's message showed in the history only once it reached the busy session, after its earlier turn ended."""
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Wait for the reminder preview", "2026-01-15T09:00:00Z")
    conn.execute(
        "INSERT INTO messages (author, item_id, session_id, step_id, text, state, created_at)"
        " VALUES ('user', ?, ?, ?, 'Merge it into main', 'queued', '2026-01-15T11:00:00Z')",
        (item["id"], SESSION_A, step["id"]),
    )
    path = transcript(
        transcripts,
        reply("2026-01-15T11:30:00.000Z", "Reminder preview added.", "m1"),
        turn("2026-01-15T11:30:05.000Z", 9_000_000),
    )
    history.read_turns(conn, SESSION_A, path)

    first, second = history.item_history(conn, item["id"], datetime(2026, 1, 15, 11, 31, tzinfo=UTC), set())["entries"]
    assert first["answer"]["kind"] == "reply"
    assert first["answer"]["text"] == "Reminder preview added."
    assert second["at"] == "2026-01-15T11:00:00Z"
    assert second["you"] == {"kind": "message", "text": "Merge it into main"}
    assert second["answer"]["kind"] == "unsent"
    # The time runs on in the exchange before it, to now; the waiting message holds none until delivered.
    assert (first["after"]["time"]["from"], first["after"]["time"]["to"]) == ("2026-01-15T09:00:00Z", "2026-01-15T11:31:00Z")
    assert sum(second["after"]["time"]["seconds"].values()) == 0

    conn.execute("UPDATE messages SET state = 'sent', sent_at = '2026-01-15T11:30:06Z' WHERE state = 'queued'")
    _, delivered = history.item_history(conn, item["id"], datetime(2026, 1, 15, 11, 31, tzinfo=UTC), set())["entries"]
    assert delivered["at"] == "2026-01-15T11:30:06Z"
    assert delivered["answer"]["kind"] == "waiting"


def test_a_message_taken_back_before_it_went_out_stays_out_of_the_history(world: World) -> None:
    item = put_item(world, sessions=[SESSION_A])
    conn = connect(world)
    conn.execute(
        "INSERT INTO messages (author, item_id, session_id, text, state, created_at, dismissed_at)"
        " VALUES ('user', ?, ?, 'Never mind', 'failed', '2026-01-15T11:00:00Z', '2026-01-15T11:00:05Z')",
        (item["id"], SESSION_A),
    )
    assert history.item_history(conn, item["id"], NOW, set())["entries"] == []


def test_a_press_after_a_waiting_message_folds_into_the_delivered_exchange_and_stays_in_the_story(world: World) -> None:
    item = put_item(world, sessions=[SESSION_A])
    step = put_step(world)["step"]
    conn = connect(world)
    backdate(conn, step["id"], "2026-01-15T08:00:00Z")
    message(conn, item["id"], step["id"], "Why is this needed?", "2026-01-15T09:00:00Z")
    conn.execute(
        "INSERT INTO messages (author, item_id, session_id, step_id, text, state, created_at)"
        " VALUES ('user', ?, ?, ?, 'Merge it into main', 'queued', '2026-01-15T09:30:00Z')",
        (item["id"], SESSION_A, step["id"]),
    )
    conn.execute(
        "INSERT INTO events (at, actor, kind, item_id, step_id) VALUES ('2026-01-15T10:00:00Z', 'user', 'step.ran', ?, ?)",
        (item["id"], step["id"]),
    )
    conn.execute(
        "INSERT INTO closures (kind, ref_id, item_id, action, closed_by, closed_at, note)"
        " VALUES ('step', ?, ?, 'done', 'agent:sweep', '2026-01-15T10:05:00Z', 'posted in the thread')",
        (step["id"], item["id"]),
    )
    found = history.item_history(conn, item["id"], NOW, set())
    first, waiting = found["entries"]
    assert first["notes"] == ["Then you ran the step's command, and the step closed as done: posted in the thread"]
    assert (first["after"]["time"]["from"], first["after"]["time"]["to"]) == ("2026-01-15T09:00:00Z", "2026-01-15T12:00:00Z")
    assert first["after"]["time"]["seconds"]["waiting_on_you"] == 6900
    assert waiting["answer"]["kind"] == "unsent"
    steps = {step["id"]: db.rows(conn.execute("SELECT * FROM steps WHERE id = ?", (step["id"],)).fetchall())[0]}
    delivered = [entry for entry in found["entries"] if entry["answer"]["kind"] != "unsent"]
    told = history.story_text(conn, store.get_item(conn, item["id"]), None, delivered, steps)
    assert "ran the step's command" in told and "Merge it into main" not in told


def test_a_list_of_priorities_that_fits_the_line_needs_no_summary(world: World) -> None:
    conn = connect(world)
    assert history.goals_summary(conn, ["Lists first", "Ship A"]) is None
    assert history.goals_summary(conn, []) is None
    assert conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0] == 0


def test_a_longer_list_of_priorities_gets_a_summary_once_and_a_changed_list_a_new_one(world: World) -> None:
    conn = connect(world)
    texts = ["finish list sharing and reminder settings"]
    assert history.goals_summary(conn, texts) is None
    assert history.goals_summary(conn, texts) is None
    asked: list[tuple[str, str]] = []

    def ask(kind: str, text: str) -> str:
        asked.append((kind, text))
        return "Sharing and reminders" if text == texts[0] else "Sharing and reviews"

    while history.summarize_next(conn, ask) is not None:
        pass
    assert asked == [("goals", "finish list sharing and reminder settings")]
    assert history.goals_summary(conn, texts) == "Sharing and reminders"
    changed = [*texts, "reviews"]
    assert history.goals_summary(conn, changed) is None
    while history.summarize_next(conn, ask) is not None:
        pass
    assert asked == [("goals", texts[0]), ("goals", "\n".join(changed))]
    assert history.goals_summary(conn, changed) == "Sharing and reviews"
    assert history.goals_summary(conn, texts) == "Sharing and reminders"


def test_a_priorities_label_too_long_for_the_line_is_not_kept(world: World) -> None:
    conn = connect(world)
    texts = ["finish list sharing and reminder settings"]
    history.goals_summary(conn, texts)
    asked: list[str] = []

    def ask(kind: str, text: str) -> str:
        asked.append(text)
        return "finish list sharing and reminder settings"

    with pytest.raises(history.SummaryError):
        while history.summarize_next(conn, ask) is not None:
            pass
    assert len(asked) == history.ATTEMPTS
    assert history.goals_summary(conn, texts) is None
    failed = conn.execute("SELECT failed FROM summaries").fetchone()["failed"]
    assert "over 26 characters" in failed


def test_a_priorities_label_too_long_keeps_the_leading_subjects_that_fit(world: World) -> None:
    """A label over the limit is cut to its leading subjects, so the summaries go on."""
    conn = connect(world)
    texts = ["billing backend for the shop", "onboarding emails", "invoices"]
    history.goals_summary(conn, texts)
    while history.summarize_next(conn, lambda kind, text: "billing backend, onboarding emails") is not None:
        pass
    assert history.goals_summary(conn, texts) == "billing backend"
    assert history.goals_label("lists, exports, reviews") == "lists, exports, reviews"
    assert history.goals_label("lists, exports, reviews, plans") == "lists, exports, reviews"


def test_a_failed_priorities_summary_is_asked_for_again_at_the_retry_interval(world: World, monkeypatch) -> None:
    now = NOW
    monkeypatch.setattr(db, "now_iso", lambda: now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    conn = connect(world)
    texts = ["finish list sharing and reminder settings"]
    history.goals_summary(conn, texts)

    def out_of_usage(kind: str, text: str) -> str:
        raise history.SummaryError("both accounts are at their limit")

    with pytest.raises(history.SummaryError):
        history.summarize_next(conn, out_of_usage)
    history.goals_summary(conn, texts)
    assert history.summarize_next(conn, lambda kind, text: "Sharing and reminders") is None

    now = NOW + history.RETRY - timedelta(seconds=1)
    assert history.goals_summary(conn, texts) is None
    assert history.summarize_next(conn, lambda kind, text: "Sharing and reminders") is None

    now = NOW + history.RETRY
    assert history.goals_summary(conn, texts) is None
    while history.summarize_next(conn, lambda kind, text: "Sharing and reminders") is not None:
        pass
    assert history.goals_summary(conn, texts) == "Sharing and reminders"


def test_an_install_without_claude_asks_for_no_priorities_summary(world: World, monkeypatch) -> None:
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, providers=("codex",)))
    conn = connect(world)
    assert history.goals_summary(conn, ["finish list sharing and reminder settings"]) is None
    assert conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0] == 0


# What `claude -p --output-format json` prints, exiting 1, when the account is at its weekly limit.
LIMIT_ANSWER = {
    "type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "api_error_status": 429,
    "api_error_origin": "first_party", "api_error": "usage_limit_reached",
    "result": "You've hit your weekly limit · resets 7am (America/New_York)",
}


def test_a_run_refused_at_the_limit_says_when_the_limit_ends(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(history, "WORK_DIR", tmp_path / "summaries")
    monkeypatch.setattr(
        history.subprocess, "run",
        lambda args, **kwargs: history.subprocess.CompletedProcess(args, 1, stdout=json.dumps(LIMIT_ANSWER), stderr=""),
    )
    before = datetime.now(UTC)
    with pytest.raises(history.Limited, match="usage_limit_reached") as raised:
        history.ask_claude(config.ACCOUNTS[0], "version", LONG)
    resets = raised.value.resets
    assert resets is not None and before < resets <= before + timedelta(days=1)
    assert (resets.astimezone(ZoneInfo("America/New_York")).hour, resets.minute) == (7, 0)


def test_a_run_stopped_with_cockpit_keeps_its_text_waiting_with_a_warning(
    world: World, monkeypatch, tmp_path: Path, caplog
) -> None:
    monkeypatch.setattr(history, "WORK_DIR", tmp_path / "summaries")
    runs: list[list[str]] = []

    def stopped(args, **kwargs):
        runs.append(args)
        return history.subprocess.CompletedProcess(args, -15, stdout="", stderr="")

    monkeypatch.setattr(history.subprocess, "run", stopped)
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    with caplog.at_level("WARNING", logger="cockpit.history"):
        assert history.summarize_waiting(conn, lambda: config.ACCOUNTS[0], history.ask_claude, None, lambda: NOW) is None
    # One run, no second try, and the text is not marked failed.
    assert len(runs) == 1
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert conn.execute("SELECT COUNT(*) FROM summaries WHERE summary IS NULL AND failed IS NULL").fetchone()[0] == 1


def test_a_one_shot_run_goes_to_the_api_server_sessions_use(monkeypatch, tmp_path: Path) -> None:
    # The run loads no settings file, so the API server's address and key helper are passed to it by themselves.
    monkeypatch.setattr(history, "WORK_DIR", tmp_path / "summaries")
    config.CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    config.CLAUDE_SETTINGS.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080"}, "apiKeyHelper": "print-example-key",
        "hooks": {"Stop": []},
    }))
    ran: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> Any:
        ran.append(args)
        answer = json.dumps({"is_error": False, "result": "Ok"})
        return history.subprocess.CompletedProcess(args, 0, stdout=answer, stderr="")

    monkeypatch.setattr(history.subprocess, "run", run)
    history.ask_claude(config.ACCOUNTS[0], "version", LONG)
    args = ran[0]
    assert args[args.index("--setting-sources") + 1] == ""
    assert json.loads(args[args.index("--settings") + 1]) == {
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080"}, "apiKeyHelper": "print-example-key",
    }

    config.CLAUDE_SETTINGS.write_text(json.dumps({"model": "opus"}))
    history.ask_claude(config.ACCOUNTS[0], "version", LONG)
    assert "--settings" not in ran[1]


def test_a_one_shot_run_gets_the_api_servers_key_through_its_environment(monkeypatch, tmp_path: Path) -> None:
    # A key the settings hold in `env` reaches the run in its environment and stays off its command line.
    monkeypatch.setattr(history, "WORK_DIR", tmp_path / "summaries")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config.CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    config.CLAUDE_SETTINGS.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080", "ANTHROPIC_AUTH_TOKEN": "example-token"},
    }))
    ran: list[tuple[list[str], dict[str, str]]] = []

    def run(args: list[str], **kwargs: Any) -> Any:
        ran.append((args, kwargs["env"]))
        answer = json.dumps({"is_error": False, "result": "Ok"})
        return history.subprocess.CompletedProcess(args, 0, stdout=answer, stderr="")

    monkeypatch.setattr(history.subprocess, "run", run)
    history.ask_claude(config.ACCOUNTS[0], "version", LONG)
    args, env = ran[0]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "example-token"
    assert "PATH" in env
    assert not any("example-token" in word for word in args)

    # With no API server named, a key in the settings stays out of the run.
    config.CLAUDE_SETTINGS.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "example-key"}}))
    history.ask_claude(config.ACCOUNTS[0], "version", LONG)
    assert "ANTHROPIC_API_KEY" not in ran[1][1]


def test_a_limit_pauses_every_summary_until_it_ends_or_another_account_has_room(world: World, caplog) -> None:
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    history.goals_summary(conn, ["finish list sharing", "reminder settings and reviews"])
    personal, work = config.ACCOUNTS[0], config.ACCOUNTS[1]
    resets = NOW + timedelta(hours=18)
    asked: list[str] = []

    def at_limit(account: config.Account, kind: str, text: str) -> str:
        asked.append(account.name)
        if account is personal:
            raise history.Limited("personal: usage_limit_reached", resets)
        return "Sharing and reminders"

    def waiting() -> int:
        return conn.execute("SELECT COUNT(*) FROM summaries WHERE summary IS NULL AND failed IS NULL").fetchone()[0]

    # One run, no second try, one warning; the text is not marked failed, so it waits for the limit's end.
    with caplog.at_level("WARNING", logger="cockpit.history"):
        pause = history.summarize_waiting(conn, lambda: personal, at_limit, None, lambda: NOW)
    assert pause == history.Pause("personal", resets)
    assert asked == ["personal"]
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert waiting() == 2

    # Passes on the same account while the limit holds ask nothing.
    assert history.summarize_waiting(conn, lambda: personal, at_limit, pause, lambda: NOW + timedelta(hours=1)) == pause
    assert asked == ["personal"]

    # New work going to another account resumes them there.
    assert history.summarize_waiting(conn, lambda: work, at_limit, pause, lambda: NOW + timedelta(hours=1)) is None
    assert asked == ["personal", "work", "work"]
    assert waiting() == 0


def test_summaries_resume_on_their_own_once_the_limit_ends(world: World) -> None:
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    pause = history.Pause("personal", NOW)
    answer = history.summarize_waiting(conn, lambda: config.ACCOUNTS[0], lambda account, kind, text: "Sharing", pause, lambda: NOW)
    assert answer is None
    assert conn.execute("SELECT summary FROM summaries").fetchone()["summary"] == "Sharing"


def test_a_limit_that_names_no_end_pauses_for_the_fallback_time_from_the_refusal(world: World) -> None:
    conn = connect(world)
    history.goals_summary(conn, ["finish list sharing and reminder settings"])
    history.goals_summary(conn, ["finish list sharing", "reminder settings and reviews"])
    clock = [NOW]

    # The pass summarizes for 40 minutes before the API server refuses, so the pause counts from the refusal.
    def cooling(account: config.Account, kind: str, text: str) -> str:
        if clock[0] == NOW:
            clock[0] = NOW + timedelta(minutes=40)
            return "Sharing and reminders"
        raise history.Limited("personal: All credentials for model haiku are cooling down", None)

    pause = history.summarize_waiting(conn, lambda: config.ACCOUNTS[0], cooling, None, lambda: clock[0])
    assert pause == history.Pause("personal", NOW + timedelta(minutes=40) + history.LIMIT_PAUSE)


@pytest.mark.parametrize("stamp", ["2026-12-02T10:00+02:00", "2026-12-02 10:00:00Z", "2026-12-02T10:00"])
def test_a_transcript_time_in_another_form_is_skipped(stamp: str) -> None:
    assert history._timestamp(stamp) is None


def test_a_transcript_time_reads_as_whole_seconds() -> None:
    assert history._timestamp("2026-12-02T10:00:00.123Z") == "2026-12-02T10:00:00Z"
