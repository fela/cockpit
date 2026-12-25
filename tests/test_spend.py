from __future__ import annotations

import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cockpit import cli, config, db, spend, store
from cockpit.app import create_app
from cockpit.views import read as read_view
from tests.conftest import ORIGIN, SESSION_A, SESSION_B, World, make_session
from tests.test_api import put_card

NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
SESSION = "33333333-3333-4333-8333-333333333333"
COPY = "44444444-4444-4444-8444-444444444444"
FOLDER = "-home-sam-dev-app"


def at(minutes: int) -> str:
    """A time `minutes` after 10:00 on NOW's day, as Claude Code writes it."""
    return (NOW.replace(hour=10) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def usage(fresh: int = 0, write_5m: int = 0, write_1h: int = 0, read: int = 0, output: int = 0) -> dict[str, Any]:
    return {
        "input_tokens": fresh, "cache_creation_input_tokens": write_5m + write_1h, "cache_read_input_tokens": read,
        "output_tokens": output, "service_tier": "standard",
        "cache_creation": {"ephemeral_1h_input_tokens": write_1h, "ephemeral_5m_input_tokens": write_5m},
    }


def call(message_id: str, minutes: int, tokens: dict[str, Any], content: list[dict[str, Any]] | None = None,
         model: str = "claude-opus-5-5") -> dict[str, Any]:
    """An assistant entry with its keys in the order Claude Code writes them."""
    return {
        "parentUuid": "p", "isSidechain": False,
        "message": {
            "model": model, "id": message_id, "type": "message", "role": "assistant",
            "content": content or [{"type": "text", "text": "done"}], "stop_reason": "end_turn", "usage": tokens,
        },
        "type": "assistant", "uuid": f"u-{message_id}", "timestamp": at(minutes), "cwd": "/home/sam/dev/app",
    }


def asks_tool(entry: dict[str, Any]) -> dict[str, Any]:
    """The call, ending its reply by asking for a tool's result rather than ending the turn."""
    return entry | {"message": entry["message"] | {"stop_reason": "tool_use"}}


def peer(minutes: int, text: str) -> dict[str, Any]:
    """A message Cockpit or another session sent over the session's socket."""
    return prompt(minutes, [{"type": "text", "text": f"Another Claude session sent a message:\n{text}"}], isMeta=True)


def skill_call(message_id: str, minutes: int, skill: str) -> dict[str, Any]:
    block = {"type": "tool_use", "id": f"toolu_{message_id}", "name": "Skill", "input": {"skill": skill}}
    return call(message_id, minutes, usage(output=100), [block])


def prompt(minutes: int, text: Any, **extra: Any) -> dict[str, Any]:
    return {
        "parentUuid": "p", "isSidechain": False, "type": "user", "message": {"role": "user", "content": text},
        "uuid": f"prompt-{minutes}", "timestamp": at(minutes), "cwd": "/home/sam/dev/app", **extra,
    }


def tool_result(minutes: int) -> dict[str, Any]:
    content = [{"tool_use_id": "toolu_x", "type": "tool_result", "content": "ok"}]
    return prompt(minutes, content)


def write(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
    return path


def transcript(projects: Path, session_id: str, entries: list[dict[str, Any]]) -> Path:
    return write(projects / FOLDER / f"{session_id}.jsonl", entries)


def subagent(projects: Path, session_id: str, name: str, entries: list[dict[str, Any]]) -> Path:
    return write(projects / FOLDER / session_id / "subagents" / f"agent-{name}.jsonl", entries)


def index_of(projects: Path) -> spend.SpendIndex:
    index = spend.SpendIndex(projects)
    index.refresh(NOW)
    return index


def session_row(summary: dict[str, Any], session_id: str) -> dict[str, Any]:
    return next(row for row in summary["sessions"] if row["session_id"] == session_id)


def test_each_kind_of_token_costs_its_list_price(tmp_path: Path) -> None:
    million = 1_000_000
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(fresh=million, write_5m=million, write_1h=million, read=million, output=million)),
    ])
    use = index_of(tmp_path).summary(NOW - timedelta(days=7))["total"]
    # Opus 5.5: $4 input, 1.25 times that for a 5-minute cache write and 2 times for an hour, $0.20 a cache read,
    # $20 output.
    assert use["tokens"] == {"fresh": million, "cache_write": 2 * million, "cache_read": million, "output": million}
    assert use["usd_by_kind"] == {"fresh": 4.0, "cache_write": 13.0, "cache_read": 0.2, "output": 20.0}
    assert use["usd"] == 37.2
    assert use["week_percent"] == round(37.2 / spend.WEEK_LIST_USD * 100, 2)
    assert use["plan_usd"] == round(37.2 / spend.WEEK_LIST_USD * 100 * spend.PLAN_USD_PER_PERCENT, 2)
    assert use["calls"] == 1


def test_fable_5_2_costs_its_own_list_price(tmp_path: Path) -> None:
    million = 1_000_000
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(fresh=million, read=million, output=million), model="claude-fable-5-2"),
    ])
    use = index_of(tmp_path).summary(NOW - timedelta(days=7))["total"]
    # Fable 5.2: $8 input, $0.20 a cache read, $40 output, below Fable 5.1's $10, $0.25 and $50.
    assert use["usd_by_kind"] == {"fresh": 8.0, "cache_write": 0.0, "cache_read": 0.2, "output": 40.0}


def test_a_haiku_5_5_call_with_a_prompt_over_100_000_tokens_costs_five_times_as_much(tmp_path: Path) -> None:
    million = 1_000_000

    def haiku(message_id: str, minutes: int, tokens: dict[str, Any]) -> dict[str, Any]:
        return call(message_id, minutes, tokens, model="claude-haiku-5-5")

    def total(projects: Path, entries: list[dict[str, Any]]) -> float:
        """The cost of a session whose subagent made the calls in `entries`."""
        transcript(projects, SESSION, [prompt(0, "Find the config file")])
        subagent(projects, SESSION, "a1", entries)
        return index_of(projects).summary(NOW - timedelta(days=7))["total"]["usd"]

    # A prompt is the input read fresh, written to the cache and read from it. Haiku 5.5 up to 100,000 tokens of it:
    # $0.10 input, $0.01 a cache read, $0.50 output.
    short = usage(fresh=50_000, write_5m=25_000, read=25_000, output=million)
    assert total(tmp_path / "short", [haiku("msg_1", 1, short)]) == round(
        (50_000 + 25_000 * 1.25) * 0.10 / 1e6 + 25_000 * 0.01 / 1e6 + 0.50, 2)
    # Above 100,000 tokens: $0.50 input, $0.05 a cache read, $2.50 output.
    long = usage(fresh=50_001, write_5m=25_000, read=25_000, output=million)
    assert total(tmp_path / "long", [haiku("msg_1", 1, long)]) == round(
        (50_001 + 25_000 * 1.25) * 0.50 / 1e6 + 25_000 * 0.05 / 1e6 + 2.50, 2)
    # A later entry of a subagent's reply counts the output it adds at the price of the whole call's prompt.
    growing = [haiku("msg_1", 1, usage(fresh=200_000, output=4)), haiku("msg_1", 2, usage(fresh=200_000, output=million))]
    assert total(tmp_path / "growing", growing) == round(200_000 * 0.50 / 1e6 + 2.50, 2)


def test_a_call_counts_once_across_its_blocks_and_a_copied_session(tmp_path: Path) -> None:
    first = call("msg_1", 1, usage(output=1000))
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), first, first | {"uuid": "u-second-block"}])
    # A copy of a session repeats the history it was copied from under the same message ids.
    transcript(tmp_path, COPY, [prompt(0, "Fix the parser"), first, call("msg_2", 5, usage(output=1000))])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    assert summary["total"]["calls"] == 2
    assert summary["total"]["tokens"]["output"] == 2000


def test_a_subagent_reply_counts_the_output_of_its_last_entry(tmp_path: Path) -> None:
    # In a subagent's transcript the entries of one reply carry a growing output count.
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=10))])
    first = call("msg_sub", 2, usage(read=5000, output=4))
    subagent(tmp_path, SESSION, "a1", [first, first | {"uuid": "u-b"}, call("msg_sub", 3, usage(read=5000, output=900))])
    use = index_of(tmp_path).summary(NOW - timedelta(days=7))["total"]
    assert (use["calls"], use["tokens"]["cache_read"], use["tokens"]["output"]) == (2, 5000, 910)
    assert use["subagent_usd"] == round(5000 * 0.2 / 1e6 + 900 * 20 / 1e6, 2)


def test_a_turn_runs_from_one_prompt_to_the_next(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Message from Sam via Cockpit: fix the parser"),
        call("msg_1", 1, usage(output=1000)),
        tool_result(2),
        call("msg_2", 3, usage(output=1000)),
        prompt(4, "<task-notification>the tests finished</task-notification>"),
        call("msg_3", 5, usage(output=1000)),
        prompt(6, [{"type": "text", "text": "<system-reminder>a reminder</system-reminder>"}], isMeta=True),
        prompt(7, [{"type": "text", "text": "Another Claude session sent a message: rebase"}], isMeta=True),
        call("msg_4", 8, usage(output=1000)),
        prompt(9, "and the docs"),
        call("msg_5", 10, usage(output=1000)),
    ])
    row = session_row(index_of(tmp_path).summary(NOW - timedelta(days=7)), SESSION)
    assert row["turns"] == 3
    assert row["use"]["calls"] == 5
    assert row["first_prompt"] == "Message from Sam via Cockpit: fix the parser"


def test_work_after_a_background_task_woke_the_session_continues_its_turn(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Review the PR with a subagent in the background"),
        asks_tool(call("msg_1", 1, usage(output=1000))),
        tool_result(2),
        # The reply ends the turn while the subagent works.
        call("msg_2", 3, usage(output=1000)),
        peer(4, '<agent-message from="a1">The review found nothing</agent-message>'),
        asks_tool(call("msg_3", 5, usage(output=1000))),
        tool_result(6),
        call("msg_4", 7, usage(output=1000)),
        prompt(8, "Now the docs"),
        asks_tool(call("msg_5", 9, usage(output=1000))),
        # A notice that arrives while the session works does not wake it.
        prompt(10, "<task-notification>the tests finished</task-notification>"),
        call("msg_6", 11, usage(output=1000)),
    ])
    row = session_row(index_of(tmp_path).summary(NOW - timedelta(days=7)), SESSION)
    assert row["turns"] == 2
    assert row["use"]["calls"] == 6
    # msg_3 and msg_4: 2,000 output tokens at $20 per million.
    assert row["use"]["woken_usd"] == 0.04


def test_a_call_that_writes_the_cached_prompt_again_is_a_cache_miss(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        # The first call writes the prompt to the cache: a new prompt, no miss.
        asks_tool(call("msg_1", 1, usage(write_1h=100_000, output=100))),
        tool_result(2),
        # Reads what msg_1 cached and writes the end of the prompt: no miss.
        call("msg_2", 3, usage(read=100_000, write_1h=600, output=100)),
        prompt(4, "and the docs"),
        # Two minutes later the start of the prompt changed: 60,000 of the 100,600 cached tokens written again.
        asks_tool(call("msg_3", 6, usage(read=40_600, write_5m=60_000, output=100))),
        tool_result(7),
        # After a pause of over an hour the cache expired: all of it written again, 1,000 of it fresh.
        asks_tool(call("msg_4", 80, usage(fresh=1_000, write_1h=99_600, output=100))),
    ])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    use = summary["total"]
    assert use["misses"] == 2
    assert use["miss_tokens"] == 60_000 + 100_600
    # Opus 5.5: msg_3 writes at $5 per million against $0.20 a cache read; msg_4 pays $4 for a fresh token and $8
    # for an hour's write, $7.96 on average, against $0.20.
    miss_3 = 60_000 * (5.0 - 0.2) / 1e6
    miss_4 = 100_600 * ((1_000 * 4.0 + 99_600 * 8.0) / 100_600 - 0.2) / 1e6
    assert use["miss_usd"] == round(miss_3 + miss_4, 2)
    assert use["paused_miss_usd"] == round(miss_4, 2)
    # The turn with the costliest misses first.
    assert [turn["prompt"] for turn in summary["miss_turns"]] == ["and the docs"]
    assert summary["miss_turns"][0]["use"]["misses"] == 2


def test_a_compaction_or_a_subagent_starts_a_new_prompt_without_a_miss(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(write_1h=150_000, output=100)),
        {"parentUuid": None, "isSidechain": False, "type": "system", "subtype": "compact_boundary",
         "content": "Conversation compacted", "timestamp": at(2)},
        prompt(2, "This session is being continued from a previous conversation that ran out of context."),
        call("msg_2", 3, usage(read=20_000, write_1h=30_000, output=100)),
    ])
    subagent(tmp_path, SESSION, "a1", [call("msg_3", 4, usage(write_5m=50_000, output=100))])
    use = index_of(tmp_path).summary(NOW - timedelta(days=7))["total"]
    assert use["misses"] == 0
    assert use["miss_usd"] == 0


@pytest.mark.parametrize(("text", "script", "expected"), [
    ("Fix the parser", False, "typed"),
    ("Message from Sam via Cockpit:\n\nMerge it", False, "user_cockpit"),
    ("Message from Cockpit itself (automatic, not from Sam or an agent):\n\nCockpit wake-up: 2 steps changed", False, "sweep"),
    ("Message from Cockpit itself (automatic, not from Sam or an agent):\n\nCockpit pause: Sam is away", False, "sweep"),
    (f"Message from Sam via Cockpit:\n\n{config.SWEEP_PROMPT}", False, "sweep"),
    ("Message from Sam via Cockpit:\n\nCockpit check: Sam pressed Update.", False, "sweep"),
    ("Message from agent sweep via Cockpit (another agent, not Sam):\n\nGet item 5 ready", False, "sweeper_asks"),
    ("Message from agent check via Cockpit (another agent, not Sam):\n\nStep 3 is stale", False, "sweeper_asks"),
    ("Message from agent app-10 via Cockpit (another agent, not Sam):\n\nRebase", False, "session_asks"),
    ('<cross-session-message from="x">Rebase</cross-session-message>', False, "session_asks"),
    ("Message from Cockpit itself (automatic, not from Sam or an agent):\n\nClaude's usage works again", False, "cockpit"),
    ("Summarize this ticket", True, "script"),
])
def test_a_turn_names_what_started_it(text: str, script: bool, expected: str) -> None:
    assert spend.origin(text, script) == expected


def test_use_splits_by_what_started_the_turn_and_the_kind_of_session(tmp_path: Path) -> None:
    sweeper, started, typed = SESSION, COPY, "55555555-5555-4555-8555-555555555555"
    transcript(tmp_path, sweeper, [
        peer(0, "Message from Cockpit itself (automatic, not from Sam or an agent):\n\nCockpit wake-up: a step changed"),
        call("msg_1", 1, usage(output=1000)),
        peer(2, "Message from Sam via Cockpit:\n\nWhy is step 5 first?"),
        call("msg_2", 3, usage(output=2000)),
    ])
    transcript(tmp_path, started, [
        prompt(0, "Message from agent sweep via Cockpit (another agent, not Sam):\n\nGet item 5 ready"),
        call("msg_3", 1, usage(output=8000)),
        peer(2, "Message from Sam via Cockpit:\n\nMerge it"),
        call("msg_4", 3, usage(output=4000)),
    ])
    transcript(tmp_path, typed, [prompt(0, "Fix the parser"), call("msg_5", 1, usage(output=500))])
    subagent(tmp_path, typed, "abc", [call("msg_sub", 2, usage(output=3000)) | {"isSidechain": True}])
    write(tmp_path / FOLDER / "66666666-6666-4666-8666-666666666666.jsonl",
          [prompt(0, "Summarize this ticket", entrypoint="sdk-cli"), call("msg_6", 1, usage(output=100))])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    output = {row["origin"]: (row["turns"], row["use"]["tokens"]["output"]) for row in summary["origins"]}
    assert output == {
        "sweep": (1, 1000), "user_cockpit": (2, 6000), "sweeper_asks": (1, 8000), "typed": (1, 3500), "script": (1, 100),
    }
    kinds = {row["kind"]: (row["sessions"], row["use"]["tokens"]["output"]) for row in summary["session_kinds"]}
    assert kinds == {"sweeper": (1, 3000), "sweeper_started": (1, 12000), "terminal": (1, 3500), "script": (1, 100)}
    assert session_row(summary, started)["kind"] == "sweeper_started"
    assert session_row(summary, typed)["use"]["subagent_usd"] == 0.06
    # The most expensive turns first, each with its session, what started it and the start of its prompt.
    top = summary["top_turns"][0]
    assert (top["session_id"], top["origin"], top["use"]["tokens"]["output"]) == (started, "sweeper_asks", 8000)
    assert top["prompt"].endswith("Get item 5 ready")
    assert [turn["use"]["tokens"]["output"] for turn in summary["top_turns"]] == [8000, 4000, 3500, 2000, 1000, 100]


def test_a_skill_counts_the_turns_that_loaded_it(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Review the PR"),
        skill_call("msg_1", 1, "example-skill"),
        call("msg_2", 2, usage(output=10_000)),
        prompt(3, "<command-name>/cockpit</command-name>\n<command-args></command-args>"),
        skill_call("msg_3", 4, "writing-style"),
        prompt(5, "thanks"),
        call("msg_4", 6, usage(output=10_000)),
    ])
    skills = {row["skill"]: row for row in index_of(tmp_path).summary(NOW - timedelta(days=7))["skills"]}
    assert skills["example-skill"]["turns"] == 1
    assert skills["example-skill"]["sessions"] == 1
    assert skills["example-skill"]["use"]["tokens"]["output"] == 10_100
    # A turn that loaded two skills splits its use between them.
    assert skills["cockpit"]["use"]["tokens"]["output"] == 50
    assert skills["writing-style"]["use"]["tokens"]["output"] == 50
    # A turn that loaded none counts under no skill.
    assert skills[""]["use"]["tokens"]["output"] == 10_000


def test_a_subagent_counts_in_the_turn_it_started_in(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(output=1000)),
        prompt(10, "Now review it"),
        call("msg_2", 11, usage(output=1000)),
        prompt(20, "Ship it"),
        call("msg_3", 21, usage(output=1000)),
    ])
    reviewer = call("msg_sub_1", 12, usage(output=5000)) | {"isSidechain": True, "agentId": "abc"}
    subagent(tmp_path, SESSION, "abc", [
        prompt(12, "Review the diff") | {"isSidechain": True},
        reviewer,
        skill_call("msg_sub_2", 13, "writing-style"),
    ])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    row = session_row(summary, SESSION)
    assert row["turns"] == 3
    assert row["use"]["tokens"]["output"] == 3000 + 5100
    skills = {row["skill"]: row for row in summary["skills"]}
    assert skills["writing-style"]["use"]["tokens"]["output"] == 1000 + 5100
    assert skills[""]["use"]["tokens"]["output"] == 2000


def test_the_index_reads_only_what_was_appended(tmp_path: Path) -> None:
    path = transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=1000))])
    index = index_of(tmp_path)
    write(path, [call("msg_2", 2, usage(output=1000))])
    # A line Claude Code is still writing waits for the next refresh.
    partial = json.dumps(call("msg_3", 3, usage(output=1000)), separators=(",", ":"))
    with path.open("a") as handle:
        handle.write(partial[:50])
    index.refresh(NOW)
    assert index.summary(NOW - timedelta(days=7))["total"]["calls"] == 2
    with path.open("a") as handle:
        handle.write(partial[50:] + "\n")
    index.refresh(NOW)
    assert index.summary(NOW - timedelta(days=7))["total"]["calls"] == 3


def test_the_period_counts_the_turns_started_in_it(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(-3 * 24 * 60, "Old work"),
        call("msg_1", -3 * 24 * 60 + 1, usage(output=1000)),
        prompt(0, "New work"),
        call("msg_2", 1, usage(output=2000)),
    ])
    index = index_of(tmp_path)
    assert index.summary(NOW - timedelta(days=1))["total"]["tokens"]["output"] == 2000
    assert index.summary(NOW - timedelta(days=7))["total"]["tokens"]["output"] == 3000
    assert [hour["hour"] for hour in index.hours(NOW - timedelta(days=7))] == [
        at(-3 * 24 * 60)[:13] + ":00:00Z", at(0)[:13] + ":00:00Z",
    ]


def test_use_by_hour_puts_each_call_in_the_hour_it_ran(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(-3 * 24 * 60, "Old work"),
        call("msg_old", -3 * 24 * 60 + 1, usage(output=1000)),
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(output=1000)),
        call("msg_2", 70, usage(output=3000)),
    ])
    subagent(tmp_path, SESSION, "abc", [
        prompt(5, "Review the diff") | {"isSidechain": True},
        call("msg_sub", 130, usage(output=2000)) | {"isSidechain": True, "agentId": "abc"},
    ])
    index = index_of(tmp_path)
    by_hour = index.use_by_hour(NOW - timedelta(days=1))
    # One turn, started at 10:00, whose calls ran at 10:01, 11:10 and (its subagent's) 12:10.
    assert sorted(by_hour) == [at(minutes)[:13] + ":00:00Z" for minutes in (0, 60, 120)]
    usd = [by_hour[at(minutes)[:13] + ":00:00Z"] for minutes in (0, 60, 120)]
    assert usd[1] == pytest.approx(3 * usd[0])
    assert usd[2] == pytest.approx(2 * usd[0])
    assert sum(usd) == pytest.approx(index.summary(NOW - timedelta(days=1))["total"]["usd"], abs=0.01)


def test_a_session_keeps_its_kind_in_a_period_that_leaves_out_its_first_turns(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        peer(-2 * 24 * 60, "Message from Cockpit itself (automatic, not from Sam or an agent):\n\nCockpit wake-up"),
        call("msg_1", -2 * 24 * 60 + 1, usage(output=1000)),
        peer(0, "Message from Sam via Cockpit:\n\nWhy is step 5 first?"),
        call("msg_2", 1, usage(output=2000)),
    ])
    index = index_of(tmp_path)
    for days in (1, 7):
        assert session_row(index.summary(NOW - timedelta(days=days)), SESSION)["kind"] == "sweeper"


def test_a_session_started_by_a_sweep_that_made_no_call_is_still_a_sweeper(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        peer(-5, "Message from Cockpit itself (automatic, not from Sam or an agent):\n\nCockpit wake-up"),
        peer(0, "Message from Sam via Cockpit:\n\nWhy is step 5 first?"),
        call("msg_1", 1, usage(output=2000)),
    ])
    assert session_row(index_of(tmp_path).summary(NOW - timedelta(days=1)), SESSION)["kind"] == "sweeper"


def test_an_entry_laid_out_otherwise_is_read_whole(tmp_path: Path) -> None:
    entry = call("msg_1", 1, usage(output=1000))
    reordered = {"type": "assistant", "timestamp": entry["timestamp"],
                 "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage(output=1000), "content": []}}
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), reordered])
    assert index_of(tmp_path).summary(NOW - timedelta(days=7))["total"]["tokens"]["output"] == 1000


def test_a_broken_line_is_skipped_with_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = transcript(tmp_path, SESSION, [prompt(0, "Fix the parser")])
    good = json.dumps(call("msg_2", 2, usage(output=1000)), separators=(",", ":"))
    # The start of a long user entry, then a whole assistant entry, on one line.
    cut = json.dumps(prompt(1, "x" * 1000), separators=(",", ":"))[:600]
    broken = cut + json.dumps(call("msg_1", 1, usage(output=7)), separators=(",", ":"))
    with path.open("a") as handle:
        handle.write(broken + "\n" + good + "\n")
    with caplog.at_level(logging.WARNING):
        summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    assert summary["total"]["tokens"]["output"] == 1000
    assert "is not one transcript entry, skipped" in caplog.text


def test_use_splits_by_model_with_subagents_included(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(output=1000)),
        prompt(10, "Now find the config file"),
        call("msg_2", 11, usage(output=1000)),
    ])
    subagent(tmp_path, SESSION, "abc", [
        prompt(12, "Find the config file") | {"isSidechain": True},
        call("msg_sub_1", 12, usage(fresh=1_000_000, output=2000), model="claude-haiku-5-5"),
        call("msg_sub_2", 13, usage(output=2000), model="claude-haiku-5-5"),
    ])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    models = {row["model"]: row for row in summary["models"]}
    # The most expensive first: Haiku's million input tokens cost more than Opus's 2,000 output tokens.
    assert list(models) == ["haiku-5-5", "opus-5-5"]
    assert (models["opus-5-5"]["turns"], models["opus-5-5"]["use"]["tokens"]["output"]) == (2, 2000)
    # Haiku 5.5, all of it in the subagent: $0.50 input and $2.50 output per million tokens for the call with a prompt
    # over 100,000 tokens, $0.50 output for the other.
    haiku = models["haiku-5-5"]
    assert (haiku["turns"], haiku["sessions"], haiku["use"]["calls"]) == (1, 1, 2)
    assert haiku["use"]["usd"] == haiku["use"]["subagent_usd"] == round(0.50 + 2000 * 2.50 / 1e6 + 2000 * 0.50 / 1e6, 2)
    assert haiku["prices"] == {"input": 0.10, "output": 0.50, "cache_read": 0.01}
    assert sum(row["use"]["usd"] for row in summary["models"]) == pytest.approx(summary["total"]["usd"], abs=0.01)


def test_a_model_without_a_price_is_named(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=1000), model="claude-x-9")])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=7))
    assert summary["unpriced_models"] == ["claude-x-9"]
    assert summary["total"]["calls"] == 0
    assert "no price for Claude model 'claude-x-9'" in caplog.text


def test_calls_on_another_model_count_apart(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A Claude Code session that fell back to another model through the model hub: those calls are no Claude use and count
    apart in tokens, a subagent's too, with a reply's later entries adding only their output (SPEC SESSION-12)."""
    transcript(tmp_path, SESSION, [
        {"type": "custom-title", "customTitle": "Parser fix"},
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(fresh=10, write_5m=5, read=1000, output=100), model="example-model"),
        call("msg_2", 2, usage(output=1000)),
        # Before the period.
        call("msg_0", -2 * 24 * 60, usage(fresh=7, output=7), model="example-model"),
    ])
    subagent(tmp_path, SESSION, "abc", [
        call("msg_sub", 3, usage(fresh=1, output=20), model="example-model"),
        call("msg_sub", 3, usage(fresh=1, output=50), model="example-model"),
    ])
    summary = index_of(tmp_path).summary(NOW - timedelta(days=1))
    assert summary["unpriced_models"] == []
    assert [row["model"] for row in summary["models"]] == ["opus-5-5"]
    assert (summary["total"]["calls"], summary["total"]["tokens"]["output"]) == (1, 1000)
    assert summary["other_models"] == {
        "calls": 2, "tokens": {"fresh": 16, "cached": 1000, "output": 150},
        "sessions": [{
            "session_id": SESSION, "title": "Parser fix", "first_prompt": "Fix the parser", "cwd": "/home/sam/dev/app",
            "models": ["example-model"], "first": at(1), "last": at(3), "calls": 2,
            "tokens": {"fresh": 16, "cached": 1000, "output": 150},
        }],
    }
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_the_page_shows_use_per_session_and_skill(world: World) -> None:
    projects = world.spend_index.projects_dir
    transcript(projects, SESSION_A, [
        prompt(0, "Fix the parser"), skill_call("msg_1", 1, "example-skill"), call("msg_2", 2, usage(read=1_000_000)),
    ])
    transcript(projects, SESSION, [{"type": "custom-title", "customTitle": "Parser fix"}, prompt(0, "x"),
                                   call("msg_3", 1, usage(output=1000))])
    world.spend_index.refresh(datetime.now(UTC))
    body = world.client.get("/api/spend", params={"period": "35"}).json()
    names = {row["session_id"]: row["name"] for row in body["sessions"]}
    # A session Cockpit lists shows Cockpit's name for it; others their own title or first prompt.
    assert names == {SESSION_A: f"session {SESSION_A[:4]}", SESSION: "Parser fix"}
    assert [row["skill"] for row in body["skills"]] == ["example-skill", ""]
    assert [row["origin"] for row in body["origins"]] == ["typed"]
    assert [row["kind"] for row in body["session_kinds"]] == ["terminal"]
    assert [row["model"] for row in body["models"]] == ["opus-5-5"]
    assert len(body["top_turns"]) == 2
    assert world.client.get("/api/spend", params={"period": "36"}).status_code == 400
    [row] = [row for row in world.client.get("/api/state").json()["sessions"] if row["session_id"] == SESSION_A]
    assert row["spend"]["usd"] == 0.2
    assert row["spend"]["tokens"]["cache_read"] == 1_000_000


def test_the_graph_per_day_counts_use_per_hour_and_closed_steps(world: World) -> None:
    projects = world.spend_index.projects_dir
    transcript(projects, SESSION, [prompt(0, "x"), call("msg_1", 1, usage(output=1000)),
                                   prompt(70, "y"), call("msg_2", 71, usage(output=2000))])
    world.spend_index.refresh(datetime.now(UTC))
    done, dismissed, _open = (put_card(world, f"review@{n}")["step"] for n in "abc")
    assert world.client.post(f"/api/steps/{done['id']}/done", json={}, headers=world.user()).status_code == 200
    assert world.client.post(f"/api/steps/{dismissed['id']}/dismiss", json={}, headers=world.user()).status_code == 200
    # The graph covers its own 30 days, whatever period the page shows.
    daily = world.client.get("/api/spend", params={"period": "1"}).json()["daily"]
    assert daily["since"] < (datetime.now(UTC) - timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [row["hour"] for row in daily["hours"]] == [at(0)[:13] + ":00:00Z", at(70)[:13] + ":00:00Z"]
    assert [row["use"]["tokens"]["output"] for row in daily["hours"]] == [1000, 2000]
    assert [row["status"] for row in daily["steps"]] == ["done", "dismissed"]


def test_this_week_starts_with_the_earliest_account_week(world: World) -> None:
    def account(email: str, resets_in_hours: int) -> dict[str, Any]:
        week = {"used_percentage": 40, "resets_at": NOW.timestamp() + resets_in_hours * 3600}
        return {"account": {"emailAddress": email}, "rate_limits": {"seven_day": week},
                "captured_at": NOW.timestamp(), "session_id": SESSION, "config_dir": "/home/sam/.claude"}

    world.claude_rate_limits.write_text(json.dumps({"accounts": {
        "sam@example.com": account("sam@example.com", 30), "sam.home@example.com": account("sam.home@example.com", 100),
    }}))
    body = world.client.get("/api/spend", params={"period": "week"}).json()
    assert body["since"] == (NOW + timedelta(hours=30) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [entry["email"] for entry in body["limits"]["accounts"]] == ["sam@example.com", "sam.home@example.com"]
    assert body["codex"] == {"total": dict.fromkeys(["fresh", "cached", "output", "reasoning"], 0), "calls": 0,
                             "sessions": [], "accounts": [], "week_percent": 0, "weeks": 0}
    assert body["daily"]["codex_hours"] == []


def test_the_usage_page_is_served(world: World) -> None:
    response = world.client.get("/usage")
    assert response.status_code == 200
    assert "usage.js" in response.text


class CountedLock:
    """A lock that counts how often it was taken."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.taken = 0

    def __enter__(self) -> None:
        self.lock.acquire()
        self.taken += 1

    def __exit__(self, *exc: object) -> None:
        self.lock.release()

    def locked(self) -> bool:
        return self.lock.locked()


def test_a_refresh_counts_what_a_transcript_gained_under_one_lock(tmp_path: Path) -> None:
    # A refresh that takes the lock once per line lets the page's polls take it in between every two lines, so the
    # refresh holds the lock once for all the lines a transcript gained.
    transcript(tmp_path, SESSION, [prompt(0, "x"), call("msg_0", 1, usage(output=10))])
    index = index_of(tmp_path)
    transcript(tmp_path, SESSION, [call(f"msg_{number}", 2, usage(output=10)) for number in range(1, 51)])
    index._lock = CountedLock()  # type: ignore[assignment]
    index.refresh(NOW)
    assert index._lock.taken == 1  # type: ignore[attr-defined]
    assert index.per_session(NOW)[SESSION]["calls"] == 51


def test_appended_lines_are_counted_before_reading_the_next_line(tmp_path: Path, monkeypatch) -> None:
    path = transcript(tmp_path, SESSION, [prompt(0, "Start")])
    index = index_of(tmp_path)
    known = index._files[path]
    offset = known.offset
    transcript(tmp_path, SESSION, [call("first", 1, usage(output=10)), call("second", 2, usage(output=20))])
    original_open = Path.open

    class StreamingFile:
        def __enter__(self):
            self.handle = original_open(path, "rb")
            return self

        def __exit__(self, *args):
            self.handle.close()

        def seek(self, at):
            return self.handle.seek(at)

        def __iter__(self):
            for number, raw in enumerate(self.handle):
                assert index._lock.locked()
                if number:
                    assert known.offset > offset
                    assert "first" in index._seen
                yield raw

    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: StreamingFile())
    index.refresh(NOW)
    assert index.per_session(NOW)[SESSION]["calls"] == 2


@pytest.mark.parametrize("kind", ["api-request", "api-request-blob"])
@pytest.mark.parametrize("compact", [True, False])
def test_request_snapshots_skip_body_decoding_and_keep_offsets(tmp_path: Path, monkeypatch, kind, compact) -> None:
    path = transcript(tmp_path, SESSION, [prompt(0, "Start"), call("reply", 1, usage(output=10))])
    index = index_of(tmp_path)
    before = index._files[path]
    # Request records can hold copies of earlier messages and arbitrary tool data, including supplementary Unicode.
    request = {"type": kind, "message": {"content": "\U0001f600" * 250_000,
                                       "history": [prompt(0, "Copied prompt"), call("copied", 1, usage(output=50))]}}
    line = json.dumps(request, ensure_ascii=False, separators=(",", ":") if compact else None) + "\n"
    with path.open("a") as handle:
        handle.write(line)
    # Watch the decoded-line parser so snapshots are skipped before body decoding.
    decode = spend.SpendIndex._line
    decoded = []

    def watched(self, known, text):
        decoded.append(text)
        return decode(self, known, text)

    monkeypatch.setattr(spend.SpendIndex, "_line", watched)
    index.refresh(NOW)
    assert decoded == []
    assert index._files[path] is before
    assert before.offset == path.stat().st_size
    assert len(before.turns) == 1
    assert index._seen == {"reply": (10, before)}
    assert index.per_session(NOW)[SESSION]["calls"] == 1


def test_page_polls_sum_the_use_once_per_change(tmp_path: Path, monkeypatch) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "x"), call("msg_1", 1, usage(output=10)),
                                   call("msg_2", 2, usage(output=10), model="claude-sonnet-5-5")])
    index = index_of(tmp_path)
    sessions = index._sessions
    calls = []

    def counted() -> dict[str, list[spend.Transcript]]:
        calls.append(1)
        return sessions()

    monkeypatch.setattr(index, "_sessions", counted)
    for _ in range(3):
        assert index.per_session(NOW)[SESSION]["calls"] == 2
        assert len(index.wrong_models(NOW, {})) == 1
    assert len(calls) == 2
    transcript(tmp_path, SESSION, [call("msg_3", 3, usage(output=10))])
    index.refresh(NOW)
    assert index.per_session(NOW)[SESSION]["calls"] == 3
    assert index.wrong_models(NOW, {})[0]["back"] is True
    assert len(calls) == 4


def test_lines_counted_before_an_unexpected_error_reach_the_page(tmp_path: Path) -> None:
    path = transcript(tmp_path, SESSION, [prompt(0, "x"), call("msg_1", 1, usage(output=10))])
    index = index_of(tmp_path)
    assert index.per_session(NOW)[SESSION]["calls"] == 1
    write(path, [call("msg_2", 2, usage(output=10)), {"type": "user", "message": ["bad"], "timestamp": at(3)}])
    with pytest.raises(AttributeError):
        index.refresh(NOW)
    assert index.per_session(NOW)[SESSION]["calls"] == 2


def test_wrong_models_read_the_settings_outside_the_lock(tmp_path: Path, monkeypatch) -> None:
    # A settings read made while holding the lock can fail with "too many open files" and leave the lock held.
    transcript(tmp_path, SESSION, [prompt(0, "x"), call("msg_1", 1, usage(output=10), model="claude-sonnet-5-5"),
                                   call("msg_2", 2, usage(output=10))])
    index = index_of(tmp_path)
    read = index._settings_models
    held = []

    def watched(cwd: str) -> list[str]:
        held.append(index._lock.locked())
        return read(cwd)

    monkeypatch.setattr(index, "_settings_models", watched)
    assert len(index.wrong_models(NOW, {})) == 1
    assert held == [False]


def test_recent_use_counts_the_last_ten_minutes_of_a_session_and_its_subagents(tmp_path: Path) -> None:
    index = spend.SpendIndex(tmp_path)
    transcript(tmp_path, SESSION, [prompt(0, "x"), call("msg_1", 1, usage(read=1_000_000)),
                                   call("msg_2", 30, usage(read=1_000_000)), call("msg_3", 38, usage(output=10_000))])
    write(tmp_path / FOLDER / SESSION / "subagents" / "agent-a.jsonl", [call("msg_4", 39, usage(output=10_000))])
    index.refresh(datetime.now(UTC))
    # At 10:40 the last ten minutes hold msg_2 to msg_4: 0.2 + 0.2 + 0.2 dollars at Opus 5.5's prices.
    use = index.per_session(NOW.replace(hour=10, minute=40))[SESSION]
    assert use["recent_usd"] == 0.6
    assert index.per_session(NOW.replace(hour=11, minute=0))[SESSION]["recent_usd"] == 0


def test_the_cache_keeps_the_lifetime_of_the_latest_call_that_wrote_to_it(tmp_path: Path) -> None:
    def cache(minute: int) -> dict[str, Any] | None:
        """The session's cache at `minute` past 10:00."""
        held = index_of(tmp_path).caches().get(SESSION)
        return None if held is None else spend.cache_at(held, NOW.replace(hour=10, minute=minute))

    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_5m=100_000, output=100))])
    # Opus 5.5: writing for 5 minutes costs $5 a million against $0.20 a cache read.
    assert cache(3) == {
        "tokens": 100_000, "warm_until": at(6).replace(".000", ""), "minutes_left": 3, "lifetime_minutes": 5,
        "lifetime_estimated": False, "cold_usd": round(100_000 * (5.0 - 0.2) / 1e6, 2), "model": "claude-opus-5-5",
    }
    assert cache(7)["minutes_left"] == 0
    # An hour's write of part of the prompt keeps all of it for an hour; writing it again costs $8 a million.
    transcript(tmp_path, SESSION, [call("msg_2", 2, usage(read=100_000, write_1h=1_000, output=100))])
    assert cache(3) == {
        "tokens": 101_000, "warm_until": at(62).replace(".000", ""), "minutes_left": 59, "lifetime_minutes": 60,
        "lifetime_estimated": False, "cold_usd": round(101_000 * (8.0 - 0.2) / 1e6, 2), "model": "claude-opus-5-5",
    }
    # A call that only reads keeps the lifetime, from its own time.
    transcript(tmp_path, SESSION, [call("msg_3", 4, usage(read=101_000, output=100))])
    assert (cache(5)["warm_until"], cache(5)["lifetime_minutes"]) == (at(64).replace(".000", ""), 60)
    # A compaction starts the prompt anew: nothing is cached until a call writes to the cache again.
    transcript(tmp_path, SESSION, [
        {"parentUuid": None, "isSidechain": False, "type": "system", "subtype": "compact_boundary",
         "content": "Conversation compacted", "timestamp": at(5)},
    ])
    assert cache(6) is None
    transcript(tmp_path, SESSION, [call("msg_4", 6, usage(write_5m=20_000, output=100))])
    assert (cache(7)["tokens"], cache(7)["lifetime_minutes"]) == (20_000, 5)


def test_the_cache_is_the_one_of_the_sessions_main_conversation(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_5m=50_000, output=100))])
    # A subagent's later call has its own prompt, which the answer to the session does not use.
    subagent(tmp_path, SESSION, "a1", [call("msg_2", 2, usage(write_1h=200_000, output=100))])
    # A session that ran only on another model has no Claude cache.
    transcript(tmp_path, COPY, [prompt(0, "x"), call("msg_3", 1, usage(write_5m=10_000), model="example-model")])
    caches = index_of(tmp_path).caches()
    assert {session_id: (cache["tokens"], cache["lifetime_minutes"]) for session_id, cache in caches.items()} == {
        SESSION: (50_000, 5),
    }
    # Resumed in another folder, the session's transcript there holds its latest call.
    write(tmp_path / "-home-sam-dev-other" / f"{SESSION}.jsonl", [
        prompt(10, "Go on"), call("msg_4", 11, usage(write_1h=80_000, output=100), model="claude-sonnet-5-5"),
    ])
    cache = index_of(tmp_path).caches()[SESSION]
    assert (cache["tokens"], cache["lifetime_minutes"], cache["model"]) == (80_000, 60, "claude-sonnet-5-5")


def test_a_resumed_copy_follows_its_own_calls_after_the_replies_it_repeats(tmp_path: Path) -> None:
    first = [prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_1h=100_000, output=100))]
    transcript(tmp_path, SESSION, first)
    # Resumed in another folder, the copy repeats the first transcript's reply, then only reads from the cache.
    write(tmp_path / "-home-sam-dev-other" / f"{SESSION}.jsonl", [
        *first, prompt(10, "Go on"), call("msg_2", 11, usage(fresh=50, read=100_000, output=100)),
    ])
    cache = index_of(tmp_path).caches()[SESSION]
    assert (cache["tokens"], cache["warm_until"], cache["lifetime_minutes"]) == (100_050, at(71).replace(".000", ""), 60)


def test_a_claude_p_turn_leaves_the_conversations_cache_as_it_was(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_1h=100_000, output=100)),
        prompt(2, "Summarize the session", entrypoint="sdk-cli"),
        call("msg_2", 3, usage(write_5m=20_000, output=100), model="claude-haiku-5-5"),
    ])
    cache = index_of(tmp_path).caches()[SESSION]
    assert (cache["tokens"], cache["warm_until"], cache["lifetime_minutes"], cache["model"]) == (
        100_000, at(61).replace(".000", ""), 60, "claude-opus-5-5")


def test_a_compaction_in_the_newer_transcript_of_a_session_leaves_no_cache(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_1h=100_000, output=100))])
    write(tmp_path / "-home-sam-dev-other" / f"{SESSION}.jsonl", [
        prompt(10, "Go on"), call("msg_2", 11, usage(write_1h=120_000, output=100)),
        {"parentUuid": None, "isSidechain": False, "type": "system", "subtype": "compact_boundary",
         "content": "Conversation compacted", "timestamp": at(12)},
    ])
    assert index_of(tmp_path).caches() == {}


def test_minutes_left_counts_a_started_minute_as_warm() -> None:
    until = datetime(2026, 1, 12, 10, 5, tzinfo=UTC)
    cache = {"tokens": 1_000, "warm_until": "2026-01-12T10:05:00Z", "lifetime_minutes": 5, "lifetime_estimated": False,
             "cold_usd": 0.01, "model": "claude-opus-5-5"}
    assert spend.cache_at(cache, until - timedelta(seconds=30))["minutes_left"] == 1
    assert spend.cache_at(cache, until)["minutes_left"] == 0
    assert spend.cache_at(cache, until + timedelta(seconds=1))["minutes_left"] == 0
    assert spend.cache_at(cache, until - timedelta(minutes=4, seconds=1))["minutes_left"] == 5
    assert list(spend.cache_at(cache, until)) == [
        "tokens", "warm_until", "minutes_left", "lifetime_minutes", "lifetime_estimated", "cold_usd", "model",
    ]


def test_page_polls_work_out_the_caches_once_per_change(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("msg_1", 1, usage(write_5m=100_000, output=100))])
    index = index_of(tmp_path)
    first = index.caches()
    assert index.caches() is first
    index.refresh(NOW)
    assert index.caches() is first
    transcript(tmp_path, SESSION, [call("msg_2", 2, usage(read=100_000, write_5m=1_000, output=100))])
    index.refresh(NOW)
    second = index.caches()
    assert second is not first
    assert second[SESSION]["tokens"] == 101_000


def test_each_step_shows_the_cache_of_the_session_that_gets_its_answer(world: World) -> None:
    def stamped(message_id: str, ago: timedelta) -> dict[str, Any]:
        entry = call(message_id, 0, usage(write_1h=120_000, output=100))
        return entry | {"timestamp": (datetime.now(UTC) - ago).strftime("%Y-%m-%dT%H:%M:%S.000Z")}

    def step_of(state: dict[str, Any]) -> dict[str, Any]:
        [step] = [step for group in ("queue", "ready_next", "snoozed", "with_agents") for step in state[group]]
        return step

    projects = world.spend_index.projects_dir
    put_card(world, "review@a")
    called = stamped("msg_1", timedelta(minutes=1))
    transcript(projects, SESSION_A, [prompt(0, "Fix the parser"), called])
    world.spend_index.refresh(datetime.now(UTC))
    state = world.client.get("/api/state").json()
    cache = step_of(state)["cache"]
    until = datetime.fromisoformat(called["timestamp"]) + timedelta(hours=1)
    assert cache["warm_until"] == until.strftime("%Y-%m-%dT%H:%M:%SZ")
    # The test's own pace sets the minutes left, so a range: about 59 when it runs at full speed.
    assert 45 <= cache["minutes_left"] <= 60
    # Opus 5.5: an hour's write costs $8 a million against $0.20 a cache read.
    assert (cache["tokens"], cache["lifetime_minutes"], cache["cold_usd"], cache["model"]) == (
        120_000, 60, 0.94, "claude-opus-5-5")
    # The sweeper reads it in `cockpit get` too.
    assert f"     cache warm {cache['minutes_left']} more min, 120K tokens, $0.94 to reload cold\n" in cli.summary(state)
    # Past its hour the cache expired.
    expired = stamped("msg_2", timedelta(minutes=90))
    transcript(projects, SESSION_A, [expired])
    world.spend_index.refresh(datetime.now(UTC))
    state = world.client.get("/api/state").json()
    until = datetime.fromisoformat(expired["timestamp"]) + timedelta(hours=1)
    assert (step_of(state)["cache"]["warm_until"], step_of(state)["cache"]["minutes_left"]) == (
        until.strftime("%Y-%m-%dT%H:%M:%SZ"), 0)
    assert "     cache cold, 120K tokens\n" in cli.summary(state)
    # A Codex session's cache comes from Codex's files, which hold none for it here.
    world.cache.sessions = [replace(world.cache.sessions[0], provider="codex")]
    state = world.client.get("/api/state").json()
    assert step_of(state)["cache"] is None
    assert "cache " not in cli.summary(state)


def test_a_session_that_answered_on_another_model_is_named(tmp_path: Path) -> None:
    script, old = COPY, "55555555-5555-4555-8555-555555555555"
    transcript(tmp_path, SESSION, [
        {"type": "custom-title", "customTitle": "Parser fix"},
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(output=100)),
        call("msg_2", 2, usage(output=100), model="claude-sonnet-5-5"),
        call("msg_3", 3, usage(output=100), model="claude-sonnet-5-5"),
        # Claude Code's own note, such as an API error, names no model the session ran on.
        call("msg_4", 4, usage(output=0), model="<synthetic>"),
    ])
    # A subagent and a `claude -p` run name their own model.
    subagent(tmp_path, SESSION, "abc", [call("msg_sub", 5, usage(output=100), model="claude-haiku-5-5")])
    write(tmp_path / FOLDER / f"{script}.jsonl", [
        prompt(0, "Summarize this ticket", entrypoint="sdk-cli"), call("msg_5", 1, usage(output=100), model="claude-haiku-5-5"),
    ])
    # Two days ago is past the day the page shows it for.
    transcript(tmp_path, old, [prompt(-2880, "Fix the export format"), call("msg_6", -2879, usage(output=100), model="claude-sonnet-5-5")])
    index = index_of(tmp_path)
    assert index.wrong_models(NOW, {}) == [{
        "session_id": SESSION, "title": "Parser fix", "first_prompt": "Fix the parser", "model": "claude-sonnet-5-5",
        "claude": True, "intended": "claude-opus-5-5", "latest": "claude-sonnet-5-5", "first": at(2), "last": at(3),
        "calls": 2, "back": False,
    }]
    transcript(tmp_path, SESSION, [prompt(10, "Go on"), call("msg_7", 11, usage(output=100))])
    index.refresh(NOW)
    assert [(row["calls"], row["back"]) for row in index.wrong_models(NOW, {})] == [(2, True)]
    # A session the user started on Sonnet (SPEC SESSION-22) is wrong on Opus, and back once it is on Sonnet again.
    assert [(row["model"], row["intended"], row["calls"], row["back"])
            for row in index.wrong_models(NOW, {SESSION: spend.ModelChoices(["claude-sonnet-5-5"], True)})] == [
        ("claude-opus-5-5", "claude-sonnet-5-5", 2, False)]


def test_a_session_on_another_model_warns_also_when_it_was_chosen(tmp_path: Path) -> None:
    """The fallback restarts a session on another model; the warning shows it also after a /model pick of that model, and says it is back once its latest own call is on Claude again (SPEC SESSION-20)."""
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=100)),
        prompt(2, "<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args>example-model</command-args>"),
        call("msg_2", 3, usage(output=100), model="example-model"),
    ])
    index = index_of(tmp_path)
    rows = index.wrong_models(NOW, {})
    assert [(row["model"], row["claude"], row["latest"], row["calls"], row["back"]) for row in rows] == [
        ("example-model", False, "example-model", 1, False)]
    assert index.latest_models() == {SESSION: "example-model"}
    transcript(tmp_path, SESSION, [call("msg_3", 4, usage(output=100))])
    index.refresh(NOW)
    assert [(row["latest"], row["back"]) for row in index.wrong_models(NOW, {})] == [("claude-opus-5-5", True)]
    assert index.latest_models() == {SESSION: "claude-opus-5-5"}


def test_the_latest_model_is_the_one_of_the_sessions_own_latest_call(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Sweep"), call("msg_1", 1, usage(output=100)),
        call("msg_2", 2, usage(output=100), model="claude-opus-4-8"),
        # Claude Code's own note names no model the session ran on.
        call("msg_3", 3, usage(output=0), model="<synthetic>"),
    ])
    # A subagent names its own model.
    subagent(tmp_path, SESSION, "abc", [call("msg_sub", 4, usage(output=100), model="claude-haiku-5-5")])
    index = index_of(tmp_path)
    assert index.latest_model(SESSION) == "claude-opus-4-8"
    assert index.latest_model(COPY) is None


def test_a_wrong_model_counts_by_the_turn_it_answered(tmp_path: Path) -> None:
    started_by_script = "55555555-5555-4555-8555-555555555555"
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"),
        call("msg_1", 1, usage(output=100), model="claude-sonnet-5-5"),
        # A terminal session resumed by `claude -p` with a model of its own.
        prompt(2, "Summarize the session", entrypoint="sdk-cli"),
        call("msg_2", 3, usage(output=100), model="claude-haiku-5-5"),
    ])
    # A `claude -p --fork-session` copy repeats the session's reply, whichever transcript is read first.
    write(tmp_path / "-home-sam" / f"{COPY}.jsonl", [
        prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=100), model="claude-sonnet-5-5"),
        prompt(4, "Summarize the session", entrypoint="sdk-cli"), call("msg_3", 5, usage(output=100)),
    ])
    # A session a `claude -p` run started and someone then resumed in the terminal.
    transcript(tmp_path, started_by_script, [
        prompt(0, "Summarize this ticket", entrypoint="sdk-cli"),
        call("msg_4", 1, usage(output=100), model="claude-haiku-5-5"),
        prompt(2, "Now fix it", entrypoint="cli"),
        call("msg_5", 3, usage(output=100), model="claude-sonnet-5-5"),
    ])
    # All three started from Cockpit on the main model.
    started = dict.fromkeys((SESSION, COPY, started_by_script), spend.ModelChoices([config.MAIN_MODEL], True))
    rows = index_of(tmp_path).wrong_models(NOW, started)
    assert sorted((row["session_id"], row["model"], row["calls"]) for row in rows) == [
        (SESSION, "claude-sonnet-5-5", 1), (COPY, "claude-sonnet-5-5", 1), (started_by_script, "claude-sonnet-5-5", 1),
    ]


def test_a_session_started_elsewhere_is_judged_by_the_model_it_started_on(tmp_path: Path) -> None:
    # Another session started this one on Haiku on purpose (`claude --bg --model claude-haiku-5-5`), outside Cockpit.
    transcript(tmp_path, SESSION, [
        prompt(0, "Reply with the single word: ready"), call("msg_1", 1, usage(output=10), model="claude-haiku-5-5"),
    ])
    index = index_of(tmp_path)
    assert index.wrong_models(NOW, {}) == []
    # A later reply on another model is still a change from the one it started on.
    transcript(tmp_path, SESSION, [prompt(2, "Go on"), call("msg_2", 3, usage(output=10), model="claude-sonnet-5-5")])
    index.refresh(NOW)
    assert [(row["model"], row["intended"], row["back"]) for row in index.wrong_models(NOW, {})] == [
        ("claude-sonnet-5-5", "claude-haiku-5-5", False)]
    # Started from Cockpit on the main model, its first reply on Haiku is already the wrong one.
    assert [(row["model"], row["calls"]) for row in index.wrong_models(NOW, {SESSION: spend.ModelChoices([config.MAIN_MODEL], True)})] == [
        ("claude-sonnet-5-5", 1), ("claude-haiku-5-5", 1)]


def test_a_typed_command_names_a_session_only_until_a_prompt_in_words(tmp_path: Path) -> None:
    typed = "<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args>fable</command-args>"
    transcript(tmp_path, SESSION, [prompt(0, typed), call("msg_1", 1, usage(output=100))])
    index = index_of(tmp_path)
    assert session_row(index.summary(NOW - timedelta(days=7)), SESSION)["first_prompt"] == "/model"
    transcript(tmp_path, SESSION, [
        prompt(2, "Fix the parser"), call("msg_2", 3, usage(output=100)),
        prompt(4, "and the docs"), call("msg_3", 5, usage(output=100)),
    ])
    index.refresh(NOW)
    assert session_row(index.summary(NOW - timedelta(days=7)), SESSION)["first_prompt"] == "Fix the parser"


def test_a_model_picked_with_model_in_the_session_is_intended(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=100)),
        prompt(2, "<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args>fable</command-args>"),
        prompt(3, "Go on"), call("msg_2", 4, usage(output=100), model="claude-fable-5-2"),
    ])
    index = index_of(tmp_path)
    assert index.wrong_models(NOW, {}) == []
    # A later switch nobody picked still warns, and the picked model counts as back.
    transcript(tmp_path, SESSION, [call("msg_3", 5, usage(output=100), model="claude-sonnet-5-5")])
    index.refresh(NOW)
    assert [(row["model"], row["back"]) for row in index.wrong_models(NOW, {})] == [("claude-sonnet-5-5", False)]
    transcript(tmp_path, SESSION, [call("msg_4", 6, usage(output=100), model="claude-fable-5-2")])
    index.refresh(NOW)
    assert [(row["model"], row["back"]) for row in index.wrong_models(NOW, {})] == [("claude-sonnet-5-5", True)]


def process_ended(minutes: int) -> dict[str, Any]:
    """The entry Claude Code writes as a session's process ends."""
    return {"type": "cost-state", "costUSD": 1.5, "timestamp": at(minutes)}


def model_note(minutes: int, model: str) -> dict[str, Any]:
    """The note a process writes when it runs on another model than the conversation last ran on."""
    return {
        "parentUuid": "p", "isSidechain": False,
        "attachment": {"type": "model", "identity": {"modelId": model, "displayName": model}},
        "type": "attachment", "uuid": f"note-{minutes}", "timestamp": at(minutes), "cwd": "/home/sam/dev/app",
    }


def test_a_model_a_session_was_restarted_on_is_intended(tmp_path: Path) -> None:
    # A session started in a terminal, ended, and continued with `claude --continue --model claude-fable-5-2`.
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"), call("msg_1", 1, usage(output=100)), process_ended(2),
        model_note(3, "claude-fable-5-2[1m]"), prompt(3, "You were restarted"),
        call("msg_2", 4, usage(output=100), model="claude-fable-5-2"),
    ])
    index = index_of(tmp_path)
    assert index.wrong_models(NOW, {}) == []
    # A switch inside a running process still warns, with no process end before its note.
    transcript(tmp_path, SESSION, [
        model_note(5, "claude-sonnet-5-5"), call("msg_3", 6, usage(output=100), model="claude-sonnet-5-5"),
    ])
    index.refresh(NOW)
    assert [row["model"] for row in index.wrong_models(NOW, {})] == ["claude-sonnet-5-5"]
    # Back on the model it was restarted on, the row says it is back there, not on the model it started on.
    transcript(tmp_path, SESSION, [call("msg_4", 7, usage(output=100), model="claude-fable-5-2")])
    index.refresh(NOW)
    [row] = index.wrong_models(NOW, {})
    assert (row["intended"], row["back"], row["latest"]) == ("claude-opus-5-5", True, "claude-fable-5-2")
    # For a session Cockpit started, the model chosen in Cockpit stays the intended one.
    launched = {SESSION: spend.ModelChoices(["claude-opus-5-5"], True)}
    assert [row["model"] for row in index.wrong_models(NOW, launched)] == ["claude-fable-5-2", "claude-sonnet-5-5"]


def test_a_model_named_in_the_folders_claude_settings_is_intended(tmp_path: Path) -> None:
    folder = tmp_path / "checkout"
    (folder / ".claude").mkdir(parents=True)
    transcript(tmp_path / "projects", SESSION, [
        prompt(0, "Fix the parser", cwd=str(folder)), call("msg_1", 1, usage(output=100)),
        call("msg_2", 2, usage(output=100), model="claude-fable-5-2"),
        call("msg_3", 3, usage(output=100), model="claude-sonnet-5-5"),
    ])
    index = index_of(tmp_path / "projects")
    assert [row["model"] for row in index.wrong_models(NOW, {})] == ["claude-sonnet-5-5", "claude-fable-5-2"]
    # Claude Code moves a running session to the model its folder's settings name, by full id or alias.
    (folder / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-fable-5-2"}))
    (folder / ".claude" / "settings.local.json").write_text(json.dumps({"model": "sonnet[1m]"}))
    assert index.wrong_models(NOW, {}) == []
    # An unreadable settings file names no model, and the error is logged.
    (folder / ".claude" / "settings.local.json").write_text("{")
    assert [row["model"] for row in index.wrong_models(NOW, {})] == ["claude-sonnet-5-5"]
    assert index.unreadable == {folder / ".claude" / "settings.local.json"}


def test_wrong_model_checks_read_each_checkout_once_and_notice_settings_edits(tmp_path: Path, monkeypatch) -> None:
    folders = [tmp_path / "first", tmp_path / "second"]
    for folder in folders:
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.json").write_text('{"model":"opus"}')
    for number, session_id in enumerate((SESSION, COPY, SESSION_A)):
        transcript(tmp_path / "projects", session_id, [
            prompt(0, "Fix the parser", cwd=str(folders[number % 2])),
            call(f"opus-{number}", 1, usage(output=100)),
            call(f"sonnet-{number}", 2, usage(output=100), model="claude-sonnet-5-5"),
        ])
    index = index_of(tmp_path / "projects")
    read = index._settings_models
    calls = []

    def counted(cwd: str) -> list[str]:
        calls.append(cwd)
        return read(cwd)

    monkeypatch.setattr(index, "_settings_models", counted)
    assert len(index.wrong_models(NOW, {})) == 3
    assert sorted(calls) == sorted(str(folder) for folder in folders)
    calls.clear()
    (folders[0] / ".claude" / "settings.local.json").write_text('{"model":"sonnet"}')
    assert [row["session_id"] for row in index.wrong_models(NOW, {})] == [COPY]
    assert sorted(calls) == sorted(str(folder) for folder in folders)


def test_wrong_model_checks_stop_reading_settings_when_calls_leave_the_window(tmp_path: Path, monkeypatch) -> None:
    transcript(tmp_path, SESSION, [
        prompt(0, "Fix the parser"), call("opus", 1, usage(output=100)),
        call("sonnet", 2, usage(output=100), model="claude-sonnet-5-5"),
    ])
    index = index_of(tmp_path)
    checked = []

    def settings(cwd: str) -> list[str]:
        checked.append(cwd)
        return []

    monkeypatch.setattr(index, "_settings_models", settings)
    boundary = datetime.fromisoformat(at(2)) + timedelta(hours=spend.WRONG_MODEL_HOURS)
    assert [row["model"] for row in index.wrong_models(boundary, {})] == ["claude-sonnet-5-5"]
    assert checked == ["/home/sam/dev/app"]
    checked.clear()
    assert index.wrong_models(boundary + timedelta(seconds=1), {}) == []
    assert checked == []


def test_recent_sessions_are_those_with_own_calls_in_the_wrong_model_window(tmp_path: Path) -> None:
    transcript(tmp_path, SESSION, [prompt(0, "Fix the parser"), call("old", 0, usage(output=100))])
    transcript(tmp_path, SESSION_A, [prompt(1, "Fix the lexer"), call("new", 2, usage(output=100))])
    index = index_of(tmp_path)
    boundary = datetime.fromisoformat(at(2)) + timedelta(hours=spend.WRONG_MODEL_HOURS)
    assert index.recent_sessions(boundary) == [SESSION_A]
    assert index.recent_sessions(boundary + timedelta(seconds=1)) == []


def test_chosen_models_reads_the_asked_sessions_only(world: World) -> None:
    conn = db.connect(world.db_path)
    for session_id, model in ((SESSION_A, "claude-opus-5-5"), (SESSION_B, "claude-fable-5-2")):
        conn.execute("INSERT INTO messages (author, session_id, text, state, created_at, via, new_options)"
                     " VALUES ('user', ?, 'Go', 'sent', ?, 'new', ?)", (session_id, at(0), json.dumps({"model": model})))
    conn.commit()
    assert {session_id: choice.models for session_id, choice in store.chosen_models(conn, [SESSION_B]).items()} == {
        SESSION_B: ["claude-fable-5-2"]}
    assert store.started_models(conn, [SESSION_A, SESSION]) == {SESSION_A: "claude-opus-5-5"}


def test_a_settings_alias_names_its_family_only() -> None:
    assert spend.names_model("fable", "claude-fable-5-2")
    assert spend.names_model("opus[1m]", "claude-opus-5-5")
    assert spend.names_model("claude-opus-5-5", "claude-opus-5-5")
    assert not spend.names_model("opus", "claude-fable-5-2")
    assert not spend.names_model("claude-opus-5", "claude-opus-5-5")


def test_the_page_names_a_session_on_another_model(world: World, monkeypatch) -> None:
    projects = world.spend_index.projects_dir
    transcript(projects, SESSION_A, [
        prompt(0, "Fix the parser"), call("msg_0", 0, usage(output=100), model="claude-opus-5-5"),
        call("msg_1", 1, usage(output=100), model="claude-fable-5-2"),
    ])
    world.spend_index.refresh(datetime.now(UTC))
    # A second session ran on the intended model only. The warning looks up the name of the session it warns about,
    # and leaves the full lookup to the page's own, which runs once.
    world.cache.sessions = [*world.cache.sessions, make_session(SESSION_B, pid=None)]
    looked_up: list[set[str]] = []
    shown_session_names = store.shown_session_names

    def spy(conn, sessions):
        looked_up.append({session.session_id for session in sessions})
        return shown_session_names(conn, sessions)

    monkeypatch.setattr(store, "shown_session_names", spy)
    state = world.client.get("/api/state").json()
    assert sorted(looked_up, key=len) == [{SESSION_A}, {SESSION_A, SESSION_B}]
    assert [(row["name"], row["model"], row["intended"], row["back"]) for row in state["wrong_models"]] == [
        (f"session {SESSION_A[:4]}", "claude-fable-5-2", "claude-opus-5-5", False),
    ]
    # The sweeper reads it in `cockpit get` too.
    assert (f"WARNING: session {SESSION_A} (session {SESSION_A[:4]}) ran on claude-fable-5-2 instead of claude-opus-5-5."
            f" It made 1 call there, the last at {at(1)}. `/model claude-opus-5-5` moves it back.") in cli.summary(state)


@pytest.mark.parametrize("initial", [None, "claude-opus-5-5"])
@pytest.mark.parametrize("launched", [True, False])
def test_deliberate_cockpit_switch_keeps_earlier_model_use_expected(world: World, initial: str | None, launched: bool) -> None:
    projects = world.spend_index.projects_dir
    started_on = initial or config.MAIN_MODEL
    transcript(projects, SESSION_A, [
        prompt(0, "Fix the parser"), call("msg_0", 0, usage(output=100), model=started_on),
        call("msg_1", 1, usage(output=100), model="claude-fable-5-2"),
    ])
    conn = db.connect(world.db_path)
    insert = (
        "INSERT INTO messages (author, session_id, text, state, created_at, via, new_options)"
        " VALUES ('user', ?, 'Continue', ?, ?, ?, ?)"
    )
    if launched:
        conn.execute(insert, (SESSION_A, "sent", at(0), "new", json.dumps({"model": initial})))
    conn.execute(insert, (SESSION_A, "sent", at(1), "socket", json.dumps({"model": "claude-fable-5-2"})))
    # Requests that have not reached the session cannot legitimise its later unrequested model.
    for state in ("queued", "sending", "failed"):
        conn.execute(insert, (SESSION_A, state, at(2), None, json.dumps({"model": "claude-sonnet-5-5"})))
    conn.commit()
    assert store.chosen_models(conn, [SESSION_A])[SESSION_A].models == (["claude-fable-5-2", started_on]
                                                            if launched else ["claude-fable-5-2"])
    assert store.chosen_models(conn, [SESSION_A])[SESSION_A].launched is launched
    assert store.started_models(conn, [SESSION_A])[SESSION_A] == "claude-fable-5-2"
    world.spend_index.refresh(datetime.now(UTC))
    assert world.client.get("/api/state").json()["wrong_models"] == []
    # An unrequested model still warns against the latest delivered choice.
    transcript(projects, SESSION_A, [call("msg_2", 2, usage(output=100), model="claude-sonnet-5-5")])
    world.spend_index.refresh(datetime.now(UTC))
    rows = world.client.get("/api/state").json()["wrong_models"]
    assert [(row["model"], row["intended"], row["back"]) for row in rows] == [
        ("claude-sonnet-5-5", "claude-fable-5-2", False)]
    # Switching back deliberately keeps both choices, with the latest first and no duplicates.
    conn.execute(insert, (SESSION_A, "sent", at(3), "socket", json.dumps({"model": started_on})))
    conn.commit()
    assert store.chosen_models(conn, [SESSION_A])[SESSION_A].models == [started_on, "claude-fable-5-2"]
    transcript(projects, SESSION_A, [call("msg_3", 3, usage(output=100), model=started_on)])
    world.spend_index.refresh(datetime.now(UTC))
    rows = world.client.get("/api/state").json()["wrong_models"]
    assert [(row["model"], row["intended"], row["back"]) for row in rows] == [
        ("claude-sonnet-5-5", started_on, True)]
    conn.close()


def test_the_page_names_a_session_on_the_fallback_model_and_counts_it_apart(world: World) -> None:
    projects = world.spend_index.projects_dir
    transcript(projects, SESSION_A, [
        prompt(0, "Fix the parser"), call("msg_0", 0, usage(output=100)),
        call("msg_1", 1, usage(fresh=10, read=500, output=100), model="example-model"),
    ])
    world.spend_index.refresh(datetime.now(UTC))
    state = world.client.get("/api/state").json()
    assert [(row["model"], row["claude"], row["back"]) for row in state["wrong_models"]] == [("example-model", False, False)]
    assert (f"NOTE: session {SESSION_A} (session {SESSION_A[:4]}) ran on example-model in place of Claude, as the fallback"
            f" while the model hub could not reach Claude. It made 1 call there, the last at {at(1)}. It moves back once"
            " the hub reaches Claude again.") in cli.summary(state)
    spent = world.client.get("/api/spend", params={"period": "7"}).json()
    assert [(row["name"], row["calls"], row["tokens"]) for row in spent["other_models"]["sessions"]] == [
        (f"session {SESSION_A[:4]}", 1, {"fresh": 10, "cached": 500, "output": 100})]


def test_a_closed_wrong_model_banner_stays_closed_while_the_session_stays_on_that_model(world: World) -> None:
    projects = world.spend_index.projects_dir
    now = datetime.now(UTC)

    def stamp(moment: datetime) -> str:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # The first call, on the intended model, comes before the wrong one at any time of day (it failed before 11:00 UTC
    # while the first call sat at 10:00 and the wrong one an hour before now).
    first = call("msg_0", 0, usage(output=100), model="claude-opus-5-5") | {"timestamp": stamp(now - timedelta(hours=2))}
    before = call("msg_1", 0, usage(output=100), model="claude-fable-5-2") | {"timestamp": stamp(now - timedelta(hours=1))}
    transcript(projects, SESSION_A, [prompt(0, "Fix the parser"), first, before])
    world.spend_index.refresh(now)
    assert len(world.client.get("/api/state").json()["wrong_models"]) == 1
    closed = world.client.post("/api/wrong-models/dismiss", headers=world.user(),
                               json={"session_id": SESSION_A, "model": "claude-fable-5-2"})
    assert closed.status_code == 200, closed.text
    assert world.client.get("/api/state").json()["wrong_models"] == []
    # Only the user closes it.
    refused = world.client.post("/api/wrong-models/dismiss", headers=world.agent(),
                                json={"session_id": SESSION_A, "model": "claude-fable-5-2"})
    assert refused.status_code == 403
    # Another block of the same reply, written after the close, keeps it closed.
    block = call("msg_1", 0, usage(output=100), model="claude-fable-5-2") | {"timestamp": stamp(now + timedelta(minutes=1))}
    transcript(projects, SESSION_A, [block])
    world.spend_index.refresh(now)
    assert world.client.get("/api/state").json()["wrong_models"] == []
    # Further replies on that model keep it closed: a session stuck on a model keeps answering there.
    later = call("msg_2", 0, usage(output=100), model="claude-fable-5-2") | {"timestamp": stamp(now + timedelta(minutes=5))}
    transcript(projects, SESSION_A, [later])
    world.spend_index.refresh(now)
    assert world.client.get("/api/state").json()["wrong_models"] == []
    # Another model in the same session is news, so it warns.
    other = call("msg_3", 0, usage(output=100), model="claude-sonnet-5-5") | {"timestamp": stamp(now + timedelta(minutes=6))}
    transcript(projects, SESSION_A, [other])
    world.spend_index.refresh(now)
    assert [row["model"] for row in world.client.get("/api/state").json()["wrong_models"]] == ["claude-sonnet-5-5"]


def test_a_wrong_model_close_goes_once_its_calls_leave_the_window(world: World) -> None:
    now = datetime.now(UTC)
    conn = db.connect(world.db_path)
    row = {"session_id": SESSION_A, "model": "claude-opus-4-8"}
    other = {"session_id": SESSION_A, "model": "claude-fable-5-2"}
    store.dismiss_wrong_model(conn, SESSION_A, "claude-opus-4-8", [row, other], now)
    assert store.not_dismissed(conn, [row, other]) == [other]
    # A later close, when the first model's calls are all older than the window, drops the first close.
    store.dismiss_wrong_model(conn, SESSION_A, "claude-fable-5-2", [other], now)
    assert store.not_dismissed(conn, [row, other]) == [row]


def test_a_wrong_model_close_goes_when_a_read_finds_its_calls_left_the_window(world: World) -> None:
    now = datetime.now(UTC)
    conn = db.connect(world.db_path)
    row = {"session_id": SESSION_A, "model": "claude-opus-4-8"}
    store.dismiss_wrong_model(conn, SESSION_A, "claude-opus-4-8", [row], now)
    assert store.not_dismissed(conn, [row]) == []
    # A day with no call on that model: the row leaves, and the read drops the close with no other close needed.
    assert store.not_dismissed(conn, []) == []
    assert store.not_dismissed(conn, [row]) == [row]


def test_a_wrong_model_close_survives_a_restart_while_the_index_is_still_counting(world: World) -> None:
    # After a restart the index starts empty and takes a while to read every transcript. Reads and
    # closes in that time keep every close, rather than only the ones found in the still empty rows.
    now = datetime.now(UTC)
    conn = db.connect(world.db_path)
    row = {"session_id": SESSION_A, "model": "claude-opus-4-8"}
    other = {"session_id": SESSION_B, "model": "claude-opus-4-8"}
    store.dismiss_wrong_model(conn, SESSION_A, "claude-opus-4-8", [row, other], now)
    assert store.not_dismissed(conn, None) == []
    store.dismiss_wrong_model(conn, SESSION_B, "claude-opus-4-8", None, now)
    assert store.not_dismissed(conn, [row, other]) == []
    assert spend.SpendIndex(world.spend_index.projects_dir).wrong_models(now, {}) is None
    investigate = world.client.post("/api/wrong-models/investigate", headers=world.user(),
                                    json={"session_id": SESSION_A, "model": "claude-opus-4-8"})
    assert investigate.status_code == 400, investigate.text


def test_investigate_on_a_wrong_model_banner_starts_a_to_do_in_cockpits_checkout(world: World) -> None:
    projects = world.spend_index.projects_dir
    now = datetime.now(UTC)

    def stamp(moment: datetime) -> str:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    first = call("msg_0", 0, usage(output=100), model="claude-opus-5-5") | {"timestamp": stamp(now - timedelta(hours=2))}
    wrong = call("msg_1", 0, usage(output=100), model="claude-fable-5-2") | {"timestamp": stamp(now - timedelta(hours=1))}
    transcript(projects, SESSION_A, [prompt(0, "Fix the parser"), first, wrong])
    world.spend_index.refresh(now)
    # The investigation runs in Cockpit's own checkout; the fixture's spec repo sits outside the checkouts.
    app = create_app(replace(world.settings, spec_repo=world.checkout), world.deliverer, world.cache, world.spend_index,
                     world.codex_index, [], read_view)
    browser = TestClient(app, base_url=ORIGIN)
    browser.cookies = world.client.cookies
    body = {"session_id": SESSION_A, "model": "claude-fable-5-2"}
    # Only the user starts one, and only for a banner Cockpit shows.
    assert browser.post("/api/wrong-models/investigate", headers=world.agent(), json=body).status_code == 403
    unknown = browser.post("/api/wrong-models/investigate", headers=world.user(), json=body | {"model": "claude-haiku-5-5"})
    assert unknown.status_code == 404, unknown.text

    made = browser.post("/api/wrong-models/investigate", headers=world.user(), json=body)
    assert made.status_code == 200, made.text
    item = made.json()
    assert item["key"].startswith("todo-")
    assert item["summary"].startswith(
        f"Investigate why session “session {SESSION_A[:4]}” ran on claude-fable-5-2 instead of claude-opus-5-5")
    assert SESSION_A in item["summary"]
    # A new session started in Cockpit's checkout with that text, and the banner closed, as the to-do follows it now.
    args, cwd = world.runner.calls[-1]
    assert cwd == world.checkout
    assert any("Investigate why session" in arg for arg in args)
    assert browser.get("/api/state").json()["wrong_models"] == []


def test_a_message_on_a_warning_starts_a_to_do_in_cockpits_checkout_and_hands_it_the_warning(world: World) -> None:
    # The session runs in Cockpit's own checkout; the fixture's spec repo sits outside the checkouts.
    app = create_app(replace(world.settings, spec_repo=world.checkout), world.deliverer, world.cache, world.spend_index,
                     world.codex_index, [], read_view)
    browser = TestClient(app, base_url=ORIGIN)
    browser.cookies = world.client.cookies
    quote = "Codex ~/.codex (sam@example.com) is signed out Codex jobs on this account fail until it signs in."
    key = "codex-sign-in:.codex"
    body = {"key": key, "text": "Take the old account out of Cockpit",
            "part": {"target": "page:next/warning", "quote": quote, "detail": ""}}
    # Only the user sends one, with the warning's key, words and the warning, and nothing else.
    assert browser.post("/api/warnings/message", headers=world.agent(), json=body).status_code == 403
    for wrong in ({**body, "text": ""}, {**body, "key": ""}, {k: v for k, v in body.items() if k != "key"},
                  {**body, "part": None}, {**body, "extra": 1},
                  {**body, "part": {"target": "next/warning", "quote": quote, "detail": ""}}):
        refused = browser.post("/api/warnings/message", headers=world.user(), json=wrong)
        assert refused.status_code == 400, (wrong, refused.text)

    assert browser.get("/api/state").json()["handed_warnings"] == {}
    made = browser.post("/api/warnings/message", headers=world.user(), json=body)
    assert made.status_code == 200, made.text
    item = made.json()["item"]
    # The warning is handed to the to-do, and stays out of Inbox while the to-do is open.
    assert made.json()["handed_warnings"] == {key: item["id"]}
    assert browser.get("/api/state").json()["handed_warnings"] == {key: item["id"]}
    assert item["key"].startswith("todo-")
    assert item["summary"].startswith("Take the old account out of Cockpit")
    assert "Attached part of the page (page:next/warning)" in item["summary"]
    assert quote in item["summary"]
    # A new session started in Cockpit's checkout with the message and the warning.
    args, cwd = world.runner.calls[-1]
    assert cwd == world.checkout
    assert any("Take the old account out of Cockpit" in arg and "signed out" in arg for arg in args)

    conn = db.connect(world.db_path)
    # A to-do merged into another hands the warning on to the item it joined.
    main = store.add_item(conn, "The Codex accounts", None, False,
                          dict.fromkeys(("provider", "model", "effort", "account")), False, None, None)
    store.merge_item(conn, item["id"], main["id"], "Both are about the Codex accounts.", "agent:test")
    assert browser.get("/api/state").json()["handed_warnings"] == {key: main["id"]}
    # Once that item ships the warning is back in Inbox while its cause holds, though its finish step still waits on
    # the user; so it is once one is done or archived.
    conn.execute("UPDATE items SET stage = 'prod' WHERE id = ?", (main["id"],))
    conn.commit()
    assert browser.get("/api/state").json()["handed_warnings"] == {}
    conn.execute("UPDATE items SET stage = 'staging' WHERE id = ?", (main["id"],))
    conn.commit()
    assert browser.get("/api/state").json()["handed_warnings"] == {key: main["id"]}
    conn.execute("UPDATE items SET stage = 'done' WHERE id = ?", (main["id"],))
    conn.commit()
    assert browser.get("/api/state").json()["handed_warnings"] == {}
    again = browser.post("/api/warnings/message", headers=world.user(), json=body).json()["item"]
    assert store.handed_warnings(conn) == {key: again["id"]}
    conn.execute("UPDATE items SET archived = 1 WHERE id = ?", (again["id"],))
    conn.commit()
    assert store.handed_warnings(conn) == {}


@pytest.mark.parametrize("period", ["week", "1", "7", "30"])
def test_usage_keeps_a_complete_reading_while_both_indexes_restart(world: World, monkeypatch, period: str) -> None:
    projects = world.spend_index.projects_dir
    transcript(projects, SESSION, [prompt(0, "Fix parser"), call("msg_saved", 1, usage(output=1000))])
    world.spend_index.refresh(datetime.now(UTC))
    world.codex_index.refresh(datetime.now(UTC))
    saved = world.client.get("/api/spend", params={"period": period}).json()
    assert saved["ready_at"] and saved["refreshing"] is False
    with db.connect(world.db_path) as conn:
        assert db.kv_get(conn, f"spend-report-v3:{period}") == saved
    for restarting in (world.spend_index, world.codex_index):
        ready_at = restarting.ready_at
        restarting.ready_at = None
        with monkeypatch.context() as patch:
            def counting(*args):
                raise AssertionError("a saved reading must bypass indexing and session listing")
            patch.setattr(world.spend_index, "summary", counting)
            patch.setattr(world.cache, "get", counting)
            assert world.client.get("/api/spend", params={"period": period}).json() == saved | {"refreshing": True}
        restarting.ready_at = ready_at
    transcript(projects, SESSION, [prompt(0, "Fix parser"), call("msg_saved", 1, usage(output=1000)),
                                   call("msg_new", 2, usage(output=2000))])
    world.spend_index.refresh(datetime.now(UTC))
    updated = world.client.get("/api/spend", params={"period": period}).json()
    assert updated["refreshing"] is False
    assert updated["total"]["tokens"]["output"] == 3000
    with db.connect(world.db_path) as conn:
        assert db.kv_get(conn, f"spend-report-v3:{period}") == updated


def test_usage_without_a_saved_reading_still_waits_for_its_first_count(world: World) -> None:
    reading = world.client.get("/api/spend", params={"period": "week"}).json()
    assert reading["ready_at"] is None
    assert reading["refreshing"] is True
    with db.connect(world.db_path) as conn:
        assert db.kv_get(conn, "spend-report-v3:week") is None
