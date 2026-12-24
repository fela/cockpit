from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cockpit import cli, config, db, sessions, spec, store, sweep_lists
from tests.conftest import ORIGIN, PUBLIC_ORIGIN, SESSION_A, SESSION_B, World
from tests.test_activity import _mac_key as mac_key
from tests.test_activity import _minute as activity_minute
from tests.test_hub import until
from tests.test_schedules import MONDAY_RUN, daily, weekly
from tests.test_schedules import check as schedules_check
from tests.test_schedules import put as schedules_put


@pytest.mark.parametrize("method,path", [("GET", "/api/state"), ("POST", "/api/permissions/requests")])
def test_loopback_requests_bypass_http_proxy(monkeypatch, method, path):
    from io import BytesIO
    from urllib.response import addinfourl

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:15432")
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setattr(cli.urllib.request, "_opener", None)
    monkeypatch.setattr(cli, "read_or_create_secret", lambda path: "private-test-token")
    monkeypatch.setattr(config, "api_base", lambda: "http://127.0.0.1:8790")
    seen = []

    def http_open(handler, request):
        seen.append(request.host)
        assert request.host == "127.0.0.1:8790"
        assert request.get_header("Authorization") == "Bearer private-test-token"
        response = addinfourl(BytesIO(b'{"ok": true}'), {}, request.full_url, 200)
        response.msg = "OK"
        return response

    monkeypatch.setattr(cli.urllib.request.HTTPHandler, "http_open", http_open)
    assert cli.call(method, path, None if method == "GET" else {}, "test") == {"ok": True}
    assert seen == ["127.0.0.1:8790"]


@pytest.mark.parametrize("contents", [None, "name = [", 'name = "Sam"'])
@pytest.mark.parametrize("args", [["--help"], ["item", "put", "--help"], ["step", "put", "--help"]])
def test_help_works_without_a_valid_setup(tmp_path, monkeypatch, capsys, contents, args):
    path = tmp_path / "setup.toml"
    if contents is not None:
        path.write_text(contents)
    monkeypatch.setattr(config, "SETUP_PATH", path)
    config.setup.cache_clear()
    try:
        with pytest.raises(SystemExit) as result:
            cli.main(args)
        assert result.value.code == 0
        assert "the user" in capsys.readouterr().out
        monkeypatch.setattr(cli, "read_or_create_secret", lambda path: "test token")
        with pytest.raises(config.SetupError):
            cli.main(["get"])
    finally:
        config.setup.cache_clear()


@pytest.mark.parametrize("args, rules", [
    (["item", "put", "--help"], ["item_id or id is refused", "agent_summary, where Cockpit keeps it, is refused",
                                 "A wait is not a stage: it goes in waiting_on", "each url a full https:// address",
                                 "one line, at most 300 characters: why the work is finished"]),
    (["step", "put", "--help"], ["item_id or item_key required: the item, by its number or its key"]),
    (["step", "done", "--help"], ["at most 300 characters"]),
    (["step", "return", "--help"], ["at most 300 characters"]),
    (["image", "add", "--help"], [f"An item holds at most {store.ITEM_IMAGES_MAX} images"]),
])
def test_help_states_the_rules_a_write_is_refused_for(capsys, args, rules):
    with pytest.raises(SystemExit):
        cli.main(args)
    out = " ".join(capsys.readouterr().out.split())
    for rule in rules:
        assert rule in out


def test_summary_and_lean_json(world: World) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": "note:a", "title": "A", "stage": "building"}, headers=world.agent())
    step = agent.post(
        "/api/steps", json={"item_key": "note:a", "need": "decide", "ask": "Pick **A**", "body": "*context*",
                            "details": [{"title": "More", "body": "x"}],
                            "command": {"run": "true", "cwd": "/tmp", "explain": "Does *nothing*."}},
        headers=world.agent(),
    ).json()["step"]
    world.client.post(f"/api/steps/{step['id']}/timer/start", headers=world.user())
    state = world.client.get("/api/state").json()
    text = cli.summary(state)
    assert f"1. Pick **A** SAM IS ON IT (changes to it wait until Sam pauses)\n     step {step['id']}, score" in text
    lean = cli.lean(state)
    queued = lean["queue"][0]
    assert "item" not in queued and "body_html" not in queued and "ask_html" not in queued
    assert queued["details"] == [{"title": "More", "body": "x"}]
    # The command as put, so a put can send it back unchanged.
    assert queued["command"] == {"run": "true", "cwd": "/tmp", "explain": "Does *nothing*."}
    resent = agent.post("/api/steps", json={"item_key": "note:a", "need": "decide", "command": queued["command"]}, headers=world.agent())
    assert resent.status_code == 200, resent.text
    assert all("last_message_html" not in session for session in lean["waiting_sessions"])


def test_sweep_start_shows_a_closing_answer_and_keeps_the_id_on_stdout(monkeypatch, capsys) -> None:
    result = {"id": "sweep-id", "closing_answers": [
        {"id": 56, "item_id": 12, "step_id": 34, "title": "Export meeting notes", "ask": "Export the notes?", "answer": "Yes"},
    ]}
    monkeypatch.setattr(cli, "call", lambda *_args: result)
    assert cli.main(["sweep", "start", "--as", "sweep"]) == 0
    output = capsys.readouterr()
    assert output.out == "sweep-id\n"
    assert "Closing answer 56 on item 12, step 34 (Export meeting notes): 'Yes'" in output.err
    assert "Step asked: 'Export the notes?'" in output.err
    assert "cockpit sweep handled ID --as sweep" in output.err
    posted = []
    monkeypatch.setattr(cli, "call", lambda *args: posted.append(args))
    assert cli.main(["sweep", "handled", "56", "--as", "sweep"]) == 0
    assert posted == [("POST", "/api/sweeps/handled", {"answer_id": 56}, "sweep")]
    assert capsys.readouterr().out == "closing answer 56 handled\n"


def test_the_sweep_board_lists_the_page_queue_in_a_line_per_step(world: World) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    steps = [("note:a", "Pick **A**", 80), ("note:b", "Read the long " + "b" * 100, 60)]
    steps += [(f"note:{name}", f"Look at {name}", score) for name, score in (("c", 50), ("d", 40))]
    steps += [("note:e", "Check the  export\n\nthen tell me", 30)]
    for key, ask, score in steps:
        agent.put("/api/items", json={"key": key, "title": key[5:].upper(), "stage": "building"}, headers=world.agent())
        put = agent.post("/api/steps", json={"item_key": key, "need": "decide", "ask": ask, "score": score}, headers=world.agent())
        assert put.status_code == 200, put.text
    state = world.client.get("/api/state").json()
    first = state["queue"][0]
    world.client.post(f"/api/steps/{first['id']}/timer/start", headers=world.user())
    state = world.client.get("/api/state").json()
    board = world.client.get("/api/sweeps/board").json()

    assert [(step["id"], step["score"]) for step in board["queue"]] == [(step["id"], step["score"]) for step in state["queue"]]
    assert [step["id"] for step in board["ready_next"]] == [step["id"] for step in state["ready_next"]]
    first_line, second = board["queue"][0], (board["queue"] + board["ready_next"])[1]
    assert first_line["user_on_it"] and not second["user_on_it"]
    assert board["unread_feedback"] == state["unread_feedback"]
    text = cli.board_text(board)
    assert f"  1. step {first['id']}, score 80, item {first['item_id']} note:a, need decide, SAM IS ON IT: Pick **A**\n" in text
    assert f" step {second['id']}, score 60, item {second['item_id']} note:b, need decide: Read the long {'b' * 100}" in text
    assert "Last sweep: never" in text
    # The fifth step waits in Ready next, its two-paragraph ask on its own line.
    waiting = board["ready_next"][0]
    assert f"Ready next:\n  - step {waiting['id']}, score 30, item {waiting['item_id']} note:e, need decide: Check the  export then tell me" in text
    assert "queued messages created over 30 min ago 0" in text
    waiting["expires_at"] = "2020-01-01T00:00:00+00:00"
    assert "need decide, expired at 2020-01-01T00:00:00+00:00: Check the  export" in cli.board_text(board)
    assert board["hub"] is None and "Model hub" not in text
    week = {"pace": "near", "used": 25, "elapsed": 40, "resets_at": "2026-02-09T04:00:00Z"}
    board["hub"] = {
        "error": None, "read_at": "2026-02-03T10:00:00Z",
        "tightness": {"claude": {"reading": "room", "hours_left": None, "next_reset": "2026-02-09T04:00:00Z", "why": "."}},
        "accounts": [{"provider": "claude", "state": "working", "week": week},
                     {"provider": "claude", "state": "signed_out", "week": None},
                     {"provider": "codex", "state": "working", "week": week | {"pace": "under", "used": 4}}],
    }
    assert cli.board_text(board).endswith(
        "Model hub: each provider's tightness, then each account's 7-day pace and week used:\n"
        "  claude: room, next reset 2026-02-09T04:00:00Z; accounts near 25%, week unread (signed_out)\n"
        "  codex: no reading; accounts under 4%"
    )
    # During a hub outage the board keeps the last read's figures and says when that read was.
    board["hub"]["error"] = "reading the CLIProxyAPI hub: HTTP 502"
    assert cli.board_text(board).endswith(
        "Model hub: each provider's tightness, then each account's 7-day pace and week used:\n"
        "  the hub's last read failed, so these figures are from its read at 2026-02-03T10:00:00Z\n"
        "  claude: room, next reset 2026-02-09T04:00:00Z; accounts near 25%, week unread (signed_out)\n"
        "  codex: no reading; accounts under 4%"
    )
    board["hub"]["error"] = None
    # A week whose numbers reset since they were read, a tightness still being worked out, and a hub not read yet.
    board["hub"]["accounts"][0]["week"] = week | {"pace": None, "used": None, "elapsed": None, "resets_at": None}
    board["hub"]["tightness"] = None
    assert cli.board_text(board).endswith(
        "Model hub: each provider's tightness, then each account's 7-day pace and week used:\n"
        "  tightness not worked out yet, or its working out failed (the server's log says)\n"
        "  claude: no reading; accounts week unread, week unread (signed_out)\n"
        "  codex: no reading; accounts under 4%"
    )
    board["hub"]["accounts"] = None
    assert cli.board_text(board).endswith(
        "\nModel hub: accounts not read yet (the hub's first read since Cockpit started is under way)"
    )


@pytest.mark.usefixtures("hub_on")
def test_the_sweep_board_reads_while_the_hub_is_not_read_yet(world: World) -> None:
    board = world.client.get("/api/sweeps/board", headers=world.agent())
    assert board.status_code == 200, board.text
    assert board.json()["hub"] == {"error": None, "read_at": None, "tightness": None, "accounts": None}
    assert "Model hub: accounts not read yet" in cli.board_text(board.json())
    # The stand-in hub address answers nothing, so the read fails with no saved accounts, and the board says so.
    failed = until(lambda: (hub := world.client.get("/api/sweeps/board", headers=world.agent()).json()["hub"])["error"] and hub)
    assert failed["accounts"] == [] and failed["read_at"]
    text = cli.board_text(world.client.get("/api/sweeps/board", headers=world.agent()).json())
    assert "the hub's last read failed, and Cockpit has no saved account figures to show" in text
    assert "these figures are from its read at" not in text


def test_the_sweep_board_says_an_archive_failed_without_its_error() -> None:
    archive = {key: None for key in sweep_lists.ARCHIVE_FIELDS}
    failed = archive | {"failure": "claude stop failed: signed in as someone@example.com"}
    state = {"items": [], "sessions": [], "snoozed": [], "waiting_sessions": [], "recent_archives": [archive | {"failure": ""}, failed]}
    part = sweep_lists.board_part(state, datetime.now(UTC))
    assert [archive["failure"] for archive in part["recent_archives"]] == ["", "the stop failed (`cockpit get` has the error)"]


def test_waiting_review_leaves_out_work_waiting_on_a_quiet_sessions_command() -> None:
    """The quiet list already shows the session (SPEC SWEEP-33), so its command wait is not listed twice."""
    old = "2026-01-01T00:00:00Z"
    item = {"group": "waiting", "archived": 0, "updated_at": old, "wait": "command", "related_sessions": ["s1"]}
    other = item | {"related_sessions": ["s2"]}
    stuck = item | {"wait": "stuck"}
    sessions = [{"session_id": "s1", "quiet_busy_since": old}, {"session_id": "s2", "quiet_busy_since": None}]
    now = datetime(2026, 1, 3, tzinfo=UTC)
    assert sweep_lists.waiting_review([item, other, stuck], sessions, now) == [other, stuck]
    # A board from a server older than the wait field still lists the item, as before.
    unmarked = {key: value for key, value in item.items() if key != "wait"}
    assert sweep_lists.waiting_review([unmarked], sessions, now) == [unmarked]
    # Later's old notes are listed too: one whose session Cockpit no longer lists shows in no other list.
    later = item | {"group": "later", "wait": None}
    assert sweep_lists.waiting_review([later], sessions, now) == [later]

def test_get_lists_items_user_added_first_while_they_wait_for_the_sweeper(world: World) -> None:
    head = (
        "Items Sam added whose session did not start. Add normally starts one. Start one for each"
        " with `cockpit send --item ID --new-in CHECKOUT`, with Sam's words as the message."
    )
    assert head not in cli.summary(world.client.get("/api/state").json())

    def add(text: str) -> dict:
        return world.client.post("/api/items/add", json={"text": text, "part": None, "pinned": False}, headers=world.user()).json()

    first = add("Call the bank")
    second = add("Approve the OAuth app\nin the console")
    handled = add("Renew passport")
    image = world.client.post(f"/api/items/{second['id']}/images", content=b"GIF89a" + b"\x00" * 8,
                              headers=world.user() | {"content-type": "image/gif"}).json()
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": handled["key"], "sessions": [SESSION_A]}, headers=world.agent())

    text = cli.summary(world.client.get("/api/state").json())
    block = (
        f"\n\n{head}\n"
        f"  item {first['id']} {first['key']}:\n    Call the bank\n"
        f"  item {second['id']} {second['key']}; images {image['id']}:\n    Approve the OAuth app\n    in the console\n"
        "\nQueue (Sam's order):"
    )
    assert block in text
    # The sweep board lists them the same way, after its steps.
    assert block.removesuffix("\nQueue (Sam's order):") in cli.board_text(world.client.get("/api/sweeps/board").json())
    assert "Renew passport" not in text.split("Queue (Sam's order):")[0]


def test_get_lists_work_no_one_moves_that_is_not_an_untriaged_to_do(world: World) -> None:
    head = "Work no one has the next move on: nothing in its wait list and no step for Sam."
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": "note:left", "title": "Fix the test hang", "stage": "planning"}, headers=world.agent())
    agent.put("/api/items", json={"key": "note:moving", "title": "Build exports", "stage": "building", "sessions": [SESSION_A]},
              headers=world.agent())
    world.client.post("/api/items/add", json={"text": "Call the bank", "part": None, "pinned": False}, headers=world.user())
    state = world.client.get("/api/state").json()
    left = next(item for item in state["items"] if item["key"] == "note:left")
    assert left["wait"] == "stuck" and left["tip"] == "no next move"

    listed = cli.summary(state).split(head)[1].split("\n\n")[0]
    assert f"  item {left['id']} note:left Fix the test hang (normal, stage planning)\n    sessions: none; unchanged" in listed
    # Work with a session is the agents', and the untriaged to-do has its own list above.
    assert "Build exports" not in listed and "Call the bank" not in listed
    # The sweep board picks its lists from the same state by the same rules, from the listed work alone.
    board, now = world.client.get("/api/sweeps/board").json(), datetime.now(UTC)
    assert cli._attention_lines(board, now) == cli._attention_lines(state, now)
    assert cli._untriaged_lines(board["items"]) == cli._untriaged_lines(state["items"])
    # A step the user snoozed is the item's next move.
    agent.put("/api/items", json={"key": "note:later", "title": "Clean up old notes"}, headers=world.agent())
    later = agent.post("/api/steps", json={"item_key": "note:later", "need": "define", "ask": "Which notes go?"},
                       headers=world.agent()).json()["step"]
    world.client.post(f"/api/steps/{later['id']}/snooze", json={"until": "2099-01-01T08:00:00Z"}, headers=world.user())
    state = world.client.get("/api/state").json()
    assert next(item for item in state["items"] if item["key"] == "note:later")["ball"] == "nobody"
    assert "Clean up old notes" not in cli.summary(state).split(head)[1].split("\n\n")[0]
    agent.put("/api/items", json={"key": "note:left", "waiting_on": [{"kind": "bot", "who": "review-bot", "until": "2026-02-05T00:00:00Z"}]},
              headers=world.agent())
    assert head not in cli.summary(world.client.get("/api/state").json())


def test_item_by_key_lists_every_step(world: World) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": "gh:example-org/app#40", "title": "PR 40"}, headers=world.agent())
    for need in ("merge", "review:abc"):  # put and closed in turn, as one task shows one card (SPEC NEXT-55)
        put = agent.post("/api/steps", json={"item_key": "gh:example-org/app#40", "need": need, "ask": need, "answers": ["Go ahead"]},
                         headers=world.agent())
        assert put.status_code == 200, put.text
        if need == "merge":
            world.client.post(f"/api/steps/{put.json()['step']['id']}/dismiss", json={}, headers=world.user())
    item = agent.get("/api/items", params={"key": "gh:example-org/app#40"}, headers=world.agent()).json()
    assert [(step["need"], step["status"]) for step in item["steps"]] == [("merge", "dismissed"), ("review:abc", "open")]
    assert agent.get("/api/items", params={"key": "note:none"}, headers=world.agent()).status_code == 404


def test_item_get_finds_an_item_by_its_number(world: World, monkeypatch, capsys) -> None:
    """Cockpit's messages name items by number, so `cockpit item get 12` finds item 12; `--json` changes nothing,
    as the output is JSON already."""
    agent = TestClient(world.client.app, base_url=ORIGIN)
    item = agent.put("/api/items", json={"key": "note:weekly", "title": "Weekly reminder"}, headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    for args in (["item", "get", str(item["id"])], ["item", "get", "note:weekly", "--json"], ["item", "get", str(item["id"]), "--json"]):
        assert cli.main(args) == 0
        shown = json.loads(capsys.readouterr().out)
        assert (shown["id"], shown["key"], shown["steps"]) == (item["id"], "note:weekly", [])
    assert cli.main(["item", "get", "999"]) == 1
    assert capsys.readouterr().err == "cockpit: GET /api/items?key=999: HTTP 404: item 999 does not exist\n"
    # A superscript digit is a key, not a number; a number past SQLite's integers names no item.
    for odd, detail in (("\u00b2", "no item with key \u00b2"), ("9223372036854775808", "item 9223372036854775808 does not exist")):
        response = agent.get("/api/items", params={"key": odd}, headers=world.agent())
        assert (response.status_code, response.json()["detail"]) == (404, detail)
    # Past Python's 4,300-digit limit on turning text into a number.
    assert agent.get("/api/items", params={"key": "9" * 4301}, headers=world.agent()).status_code == 404


def route_cli_to(world: World, monkeypatch) -> None:
    """Send the CLI's HTTP calls to the test app as an agent."""
    agent = TestClient(world.client.app, base_url=ORIGIN)

    def fetch(method: str, path: str, data: tuple[bytes, str] | None, name: str | None) -> tuple[bytes, str]:
        headers = world.agent(name or "reader")
        if data is not None:
            headers = headers | {"content-type": data[1]}
        response = agent.request(method, path, content=data[0] if data else None, headers=headers)
        if response.status_code >= 400:
            raise cli.CockpitError(f"{method} {path}: HTTP {response.status_code}: {response.json()['detail']}")
        return response.content, response.headers.get("content-type", "")

    monkeypatch.setattr(cli, "fetch", fetch)


def test_schedule_list_shows_each_schedules_timing_last_run_and_start_error(world: World, monkeypatch, capsys) -> None:
    schedules_put(world, weekly(world))
    message_id = schedules_check(world, MONDAY_RUN)[0]
    schedules_put(world, daily(world) | {"name": "app-daily"})
    world.client.post("/api/schedules/app-daily/pause", json={"paused": True}, headers=world.user())
    conn = db.connect(world.db_path)
    with db.transaction(conn):
        conn.execute("UPDATE messages SET state = 'failed', detail = 'Workspace not trusted' WHERE id = ?", (message_id,))
        conn.execute("UPDATE schedules SET error = '/gone is not a checkout' WHERE name = 'app-daily'")
    item_id = conn.execute("SELECT item_id FROM messages WHERE id = ?", (message_id,)).fetchone()[0]
    route_cli_to(world, monkeypatch)
    assert cli.main(["schedule", "list", "--json"]) == 0
    next_at = json.loads(capsys.readouterr().out)[1]["next_at"]
    assert cli.main(["schedule", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"2 app-daily: daily 09:00 in {world.checkout}, paused",
        "  could not start: /gone is not a checkout",
        f"1 app-review: monday 09:00 in {world.checkout}, next {next_at}",
        f"  last run: item {item_id}, message {message_id} failed (the workspace was not trusted)",
    ]


def test_activity_now_says_how_to_connect_a_mac_then_names_the_site_in_front(
    world: World, anonymous, monkeypatch, capsys
) -> None:
    route_cli_to(world, monkeypatch)
    assert cli.main(["activity", "now"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"no Mac connected; {config.user_name()} connects one under Your time on Cockpit",
        "nothing recorded in the last few minutes",
        "last minutes: none",
    ]
    minute = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M")
    sent = anonymous.post("/api/activity/minutes", json={"minutes": [activity_minute(minute, "Cursor", "github.com")]},
                          headers={"x-cockpit-mac-key": mac_key(world)})
    assert sent.status_code == 200, sent.text
    assert cli.main(["activity", "now"]) == 0
    heard, now, recent = capsys.readouterr().out.splitlines()
    assert heard.startswith("last heard from 20")
    assert now.startswith(f"now ({minute}") and ": github.com, " in now
    assert recent.startswith("last minutes: 1 ")
    assert cli.main(["activity", "now", "--day", "2026-11-11"]) == 1
    assert "`cockpit activity now` is this minute" in capsys.readouterr().err


def test_time_lists_a_days_timed_stretches_with_their_task(world: World, monkeypatch, capsys) -> None:
    conn = db.connect(world.db_path)
    with db.transaction(conn):
        at = "2026-01-15T00:00:00Z"
        item = conn.execute("INSERT INTO items (key, title, created_at, updated_at, updated_by)"
                            " VALUES ('note:fix', 'Fix it', ?, ?, 'test')", (at, at)).lastrowid
        step = conn.execute("INSERT INTO steps (item_id, need, ask, created_at, updated_at, updated_by)"
                            " VALUES (?, 'merge', 'Merge?', ?, ?, 'test')", (item, at, at)).lastrowid
        conn.execute("INSERT INTO time_spans (step_id, started_at, ended_at, ended_by) VALUES (?, ?, ?, 'pause')",
                     (step, "2026-01-15T09:00:00Z", "2026-01-15T09:30:00Z"))
    route_cli_to(world, monkeypatch)
    assert cli.main(["time", "--day", "2026-01-15"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-01-15: 30 minutes, last input never",
        "  2026-01-15T09:00:00Z 30 min step_timer: Fix it",
    ]


def test_feedback_mark_read_by_ids_leaves_the_rest_unread(world: World, monkeypatch, capsys) -> None:
    ids = [
        world.client.post(
            "/api/feedback", json={"text": text, "target": target, "quote": "", "detail": "", "step_id": None, "item_id": None, "seconds": 40},
            headers=world.user(),
        ).json()["id"]
        for text, target in (("general", ""), ("on a row", "spec:ONE-1"))
    ]
    route_cli_to(world, monkeypatch)
    assert cli.main(["feedback", "--mark-read", "spec-example", "--ids", str(ids[1])]) == 0
    unread = world.client.get("/api/feedback").json()
    assert [entry["id"] for entry in unread] == [ids[0]]
    assert cli.main(["feedback", "--mark-read", "spec-example", "--ids", str(ids[1])]) == 1
    assert "not unread feedback" in capsys.readouterr().err
    assert cli.main(["feedback", "--mark-read", "spec-example"]) == 1


@pytest.mark.usefixtures("spec_repos")
def test_spec_get_edit_and_put_go_through_the_server(world: World, tmp_path: Path, monkeypatch) -> None:
    route_cli_to(world, monkeypatch)
    out = tmp_path / "spec.md"
    version = cli.main(["spec", "get", "--out", str(out)]) == 0 and spec.version(out.read_text())
    row = next(line for line in out.read_text().splitlines() if line.startswith("| ONE-1"))
    (tmp_path / "old").write_text(row + "\n")
    (tmp_path / "new").write_text(row.replace("| Should |", "| Must |"))
    assert cli.main(["spec", "edit", "--as", "spec-example", "--old-file", str(tmp_path / "old"),
                     "--new-file", str(tmp_path / "new")]) == 0
    assert "| Must |" in (world.spec_repo / "docs" / "SPEC.md").read_text()
    assert cli.main(["spec", "put", "--as", "spec-example", "--version", version, str(out)]) == 1


@pytest.mark.usefixtures("spec_repos")
def test_spec_edit_says_pushed_only_when_it_pushed(world: World, tmp_path: Path, monkeypatch, capsys) -> None:
    route_cli_to(world, monkeypatch)
    row = next(line for line in (world.spec_repo / "docs" / "SPEC.md").read_text().splitlines() if line.startswith("| ONE-1"))
    (tmp_path / "old").write_text(row + "\n")
    (tmp_path / "new").write_text(row.replace("| Should |", "| Must |"))
    edit = ["spec", "edit", "--as", "spec-example", "--old-file", str(tmp_path / "old"), "--new-file", str(tmp_path / "new")]
    assert cli.main(edit) == 0
    assert "pushed to the deploy branch" in capsys.readouterr().out
    # With deploy turned off the commit stays in the checkout (spec.spec_doc), and the CLI says so.
    (tmp_path / "old").write_text(row.replace("| Should |", "| Must |") + "\n")
    (tmp_path / "new").write_text(row)
    deployed = spec.spec_doc
    monkeypatch.setattr(spec, "spec_doc", lambda repo, branch: deployed(repo, ""))
    assert cli.main(edit) == 0
    printed = capsys.readouterr().out
    assert "nothing was pushed" in printed and "pushed to the deploy branch" not in printed


def test_goals_prints_user_s_goals_most_important_first(world: World, monkeypatch, capsys) -> None:
    route_cli_to(world, monkeypatch)
    assert cli.main(["goals"]) == 0
    assert capsys.readouterr().out == "(no goals from Sam)\n"
    for text in ("Lists first", "Then the export PRs,\nmost of them"):
        world.client.post("/api/goals", json={"text": text}, headers=world.user())
    world.client.post("/api/goals/1/pause", headers=world.user())
    # The pause lands in the same second as the add in a fast run, and a goal changed when it was added prints no
    # "last changed"; the pause gets a later time of its own.
    conn = db.connect(world.db_path)
    try:
        conn.execute("UPDATE events SET at = '2099-01-01T00:00:00Z' WHERE kind = 'goal.paused'")
    finally:
        conn.close()
    assert cli.main(["goals"]) == 0
    stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d UTC"
    expected = (
        rf"1\. Goal 2, added {stamp}:\nThen the export PRs,\nmost of them\n\n"
        rf"Goal 1 \(paused by Sam: leave it aside until they resume it\), added {stamp},"
        r" last changed 2099-01-01 00:00 UTC:\n"
        "Lists first\n"
    )
    assert re.fullmatch(expected, capsys.readouterr().out)


def test_step_checked_records_the_note(world: World, monkeypatch) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    agent.put("/api/items", json={"key": "note:a", "title": "A"}, headers=world.agent())
    step = agent.post("/api/steps", json={"item_key": "note:a", "need": "n", "ask": "Ask"}, headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    assert cli.main(["step", "checked", str(step["step"]["id"]), "--as", "sweep", "--note", "PR open, CI green"]) == 0
    shown = world.client.get("/api/state").json()["queue"][0]
    assert (shown["checked_by"], shown["check_note"]) == ("agent:sweep", "PR open, CI green")


def test_image_saves_an_image_user_attached_to_a_file(world: World, tmp_path: Path, monkeypatch, capsys) -> None:
    item = world.client.post("/api/items/add", json={"text": "Fill in the form", "part": None, "pinned": False}, headers=world.user()).json()
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    image = world.client.post(f"/api/items/{item['id']}/images", content=png,
                              headers=world.user() | {"content-type": "image/png"}).json()
    route_cli_to(world, monkeypatch)
    out = tmp_path / "shot.png"
    assert cli.main(["image", "get", str(image["id"]), "--out", str(out)]) == 0
    assert out.read_bytes() == png
    assert capsys.readouterr().out == f"wrote image {image['id']} (image/png, {len(png)} bytes) to {out}\n"
    assert cli.main(["image", "get", "999", "--out", str(tmp_path / "none.png")]) == 1
    assert capsys.readouterr().err == "cockpit: GET /api/item-images/999: HTTP 404: image 999 does not exist\n"
    assert not (tmp_path / "none.png").exists()
    assert cli.main(["item", "get", item["key"]]) == 0
    assert json.loads(capsys.readouterr().out)["images"] == [{key: image[key] for key in image if key != "item_id"}]


def test_image_add_sends_a_file_by_its_signature_and_remove_takes_back_your_own(
    world: World, tmp_path: Path, monkeypatch, capsys
) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    item = agent.put("/api/items", json={"key": "gh:example-org/app#40", "title": "PR 40"},
                     headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    graph = tmp_path / "graph"  # no extension: the first bytes decide the type
    graph.write_bytes(b"RIFF\x18\x00\x00\x00WEBPVP8 " + b"\x00" * 16)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 24)  # a JPEG, whatever its name says

    assert cli.main(["image", "add", item["key"], "--file", str(graph), "--as", "app-pr"]) == 0
    by_key = int(capsys.readouterr().out)
    assert cli.main(["image", "add", str(item["id"]), "--file", str(shot), "--as", "app-pr"]) == 0
    by_id = int(capsys.readouterr().out)
    images = agent.get("/api/items", params={"key": item["key"]}, headers=world.agent()).json()["images"]
    assert [(image["id"], image["content_type"], image["added_by"]) for image in images] == [
        (by_key, "image/webp", "agent:app-pr"), (by_id, "image/jpeg", "agent:app-pr"),
    ]

    # Anything else is refused before it is sent.
    svg = tmp_path / "chart.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    sent = []
    monkeypatch.setattr(cli, "fetch", lambda *args: sent.append(args))
    for path in (svg, tmp_path / "missing.png"):
        assert cli.main(["image", "add", item["key"], "--file", str(path), "--as", "app-pr"]) == 1
    assert capsys.readouterr().err == (
        f"cockpit: {svg} is not a PNG, JPEG, GIF or WebP file, the image types Cockpit keeps\n"
        f"cockpit: cannot read {tmp_path / 'missing.png'}: No such file or directory\n"
    )
    assert sent == []

    route_cli_to(world, monkeypatch)
    assert cli.main(["image", "add", "note:none", "--file", str(graph), "--as", "app-pr"]) == 1
    assert "HTTP 404: no item with key note:none" in capsys.readouterr().err
    assert cli.main(["image", "remove", str(by_key), "--as", "sweep"]) == 1
    assert "HTTP 403" in capsys.readouterr().err
    assert cli.main(["image", "remove", str(by_key), "--as", "app-pr"]) == 0
    assert capsys.readouterr().out == f"removed image {by_key} from item {item['id']}\n"
    images = agent.get("/api/items", params={"key": item["key"]}, headers=world.agent()).json()["images"]
    assert [image["id"] for image in images] == [by_id]


def test_image_cover_makes_an_image_the_items_picture(world: World, tmp_path: Path, monkeypatch, capsys) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    item = agent.put("/api/items", json={"key": "gh:example-org/app#40", "title": "PR 40"},
                     headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)))
    assert cli.main(["image", "add", item["key"], "--file", str(shot), "--as", "app-pr"]) == 0
    image_id = int(capsys.readouterr().out)

    assert cli.main(["image", "cover", str(image_id), "--as", "app-pr"]) == 0
    assert capsys.readouterr().out == f"image {image_id} is item {item['id']}'s picture now\n"
    shown = agent.get("/api/items", params={"key": item["key"]}, headers=world.agent()).json()
    assert (shown["cover_image_id"], shown["cover_hidden"]) == (image_id, 0)

    assert cli.main(["image", "cover", "999", "--as", "app-pr"]) == 1
    assert capsys.readouterr().err == "cockpit: POST /api/item-images/999/cover: HTTP 404: image 999 does not exist\n"
    shown = agent.get("/api/items", params={"key": item["key"]}, headers=world.agent()).json()
    assert shown["cover_image_id"] == image_id


def test_page_add_update_get_and_remove(world: World, tmp_path: Path, monkeypatch, capsys) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    item = agent.put("/api/items", json={"key": "gh:example-org/app#40", "title": "PR 40"},
                     headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    report = tmp_path / "report.html"
    report.write_text("<!doctype html><title>R</title><p>Größe ✓</p>")

    assert cli.main(["page", "add", item["key"], "--file", str(report), "--title", "Plain words", "--as", "app-pr"]) == 0
    page_id = page_id_in(capsys.readouterr().out)
    report.write_text("<!doctype html><p>second version</p>")
    assert cli.main(["page", "update", str(page_id), "--file", str(report), "--title", "Plain words, v2",
                     "--as", "app-pr"]) == 0
    assert capsys.readouterr().out == f"updated page {page_id}: {ORIGIN}/pages/{page_id}\n"
    out = tmp_path / "copy.html"
    assert cli.main(["page", "get", str(page_id), "--out", str(out)]) == 0
    assert out.read_text() == "<!doctype html><p>second version</p>"
    pages = agent.get("/api/items", params={"key": item["key"]}, headers=world.agent()).json()["pages"]
    assert [(page["id"], page["title"], page["added_by"]) for page in pages] == [(page_id, "Plain words, v2", "agent:app-pr")]

    assert cli.main(["page", "add", "note:none", "--file", str(report), "--title", "x", "--as", "app-pr"]) == 1
    assert "HTTP 404: no item with key note:none" in capsys.readouterr().err
    assert cli.main(["page", "add", item["key"], "--file", str(tmp_path / "missing.html"), "--title", "x",
                     "--as", "app-pr"]) == 1
    assert "cannot read" in capsys.readouterr().err
    assert cli.main(["page", "remove", str(page_id), "--as", "app-pr"]) == 0
    assert capsys.readouterr().out == f"removed page {page_id} from item {item['id']}\n"


def test_page_unpublish_stops_sharing_a_page(world: World, tmp_path: Path, monkeypatch, capsys) -> None:
    agent = TestClient(world.client.app, base_url=ORIGIN)
    item = agent.put("/api/items", json={"key": "gh:example-org/app#41", "title": "PR 41"},
                     headers=world.agent()).json()
    route_cli_to(world, monkeypatch)
    report = tmp_path / "report.html"
    report.write_text("<!doctype html><p>first</p>")
    assert cli.main(["page", "add", item["key"], "--file", str(report), "--title", "Plain", "--as", "app-pr"]) == 0
    page_id = page_id_in(capsys.readouterr().out)
    public = world.client.post(f"/api/item-pages/{page_id}/public", json={"revision": 1},
                               headers=world.user()).json()["public_url"]

    report.write_text("<!doctype html><p>second</p>")
    assert cli.main(["page", "update", str(page_id), "--file", str(report), "--title", "Plain", "--as", "app-pr"]) == 1
    assert "page unpublish" in capsys.readouterr().err
    assert cli.main(["page", "unpublish", str(page_id), "--as", "app-pr"]) == 0
    assert capsys.readouterr().out == f"page {page_id} is shared with nobody now; its link stops working until it is shared again\n"
    visitor = TestClient(world.client.app, base_url=PUBLIC_ORIGIN)
    assert visitor.get(public.removeprefix(PUBLIC_ORIGIN)).status_code == 404
    assert cli.main(["page", "update", str(page_id), "--file", str(report), "--title", "Plain", "--as", "app-pr"]) == 0


DOWNLOADS = {
    "page": ["page", "get", "7", "--out"],
    "image": ["image", "get", "7", "--out"],
    "spec": ["spec", "get", "--out"],
}


SCRATCH_ID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


@pytest.fixture
def download_places(tmp_path: Path, monkeypatch, claude_accounts) -> dict[str, Path]:
    """The places a download may go to, all in the test's own folder: a checkouts folder holding one checkout with a
    worktree and a worktree of that, a system temp folder, a job folder in each Claude account, and a Gemini
    conversation's scratch folder in a home folder that also holds a key and a profile. The commands read from stubs
    that record each request."""
    checkouts = tmp_path / "checkouts"
    worktree = checkouts / "app/.claude/worktrees/wt"
    for folder in ("app/.git/hooks", "app/.claude/hooks", "app/docs", "app/.claude/worktrees/wt/docs",
                   "app/.claude/worktrees/wt/.claude/worktrees/inner"):
        (checkouts / folder).mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: ../../../.git/worktrees/wt\n")
    temp = tmp_path / "temp"
    temp.mkdir()
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "authorized_keys").write_text("ssh-ed25519 KEY\n")
    (home / ".bashrc").write_text("# profile\n")
    brain = home / ".gemini/antigravity-cli/brain"
    scratch = brain / SCRATCH_ID / "scratch"
    scratch.mkdir(parents=True)
    (home / ".gemini/settings.json").write_text("{}")
    monkeypatch.setattr(config, "HOME", home)
    personal, work = claude_accounts
    for account in claude_accounts:
        (account.jobs / "a1b2c3d4" / "tmp").mkdir(parents=True)
    (personal.folder / "settings.json").write_text("{}")
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, checkouts=checkouts))
    monkeypatch.setattr(cli, "SYSTEM_TEMP", temp)
    requests = []
    monkeypatch.setattr(cli, "fetch", lambda method, path, data, name: requests.append(path) or (b"<p>got</p>", "image/png"))
    monkeypatch.setattr(cli, "call", lambda method, path, body, name: requests.append(path) or {"text": "<p>got</p>", "version": "v1"})
    return {"checkouts": checkouts, "worktree": worktree, "temp": temp, "home": home, "brain": brain,
            "scratch": scratch, "personal": personal.folder, "work": work.folder, "requests": requests}


def in_place(places: dict[str, Path], out: str) -> Path:
    """`out` with its first folder name replaced by the place of that name in `download_places`."""
    first, _, rest = out.partition("/")
    return places[first] / rest if rest else places[first]


@pytest.mark.parametrize("command", DOWNLOADS)
@pytest.mark.parametrize("out", [
    "checkouts/app/docs/report.html",
    "checkouts/report.html",
    "temp/report.html",
    "temp/deeper/../report.html",
    "personal/jobs/a1b2c3d4/tmp/report.html",
    "work/jobs/a1b2c3d4/tmp/report.html",
    "worktree/report.html",
    "worktree/docs/report.html",
    "worktree/.claude/worktrees/inner/report.html",
    "scratch/report.html",
])
def test_downloads_go_to_checkouts_temp_and_job_temp_folders(download_places, command, out) -> None:
    (download_places["temp"] / "deeper").mkdir()
    target = in_place(download_places, out)
    assert cli.main([*DOWNLOADS[command], str(target)]) == 0
    assert target.resolve().read_text() == "<p>got</p>"


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_relative_download_path_counts_from_the_current_folder(download_places, monkeypatch, command) -> None:
    monkeypatch.chdir(download_places["checkouts"] / "app")
    assert cli.main([*DOWNLOADS[command], "docs/report.html"]) == 0
    assert (download_places["checkouts"] / "app" / "docs" / "report.html").read_text() == "<p>got</p>"
    assert cli.main([*DOWNLOADS[command], ".claude/settings.json"]) == 1
    assert not (download_places["checkouts"] / "app" / ".claude" / "settings.json").exists()


@pytest.mark.parametrize("command", DOWNLOADS)
@pytest.mark.parametrize("out", [
    "home/.ssh/authorized_keys",
    "home/.bashrc",
    "home/new-file",
    "personal/settings.json",
    "personal/skills/cockpit/SKILL.md",
    "personal/jobs/a1b2c3d4/state.json",
    "personal/jobs/a1b2c3d4/tmp",
    "checkouts/app/.claude/settings.json",
    "checkouts/app/.git/hooks/pre-commit",
    "checkouts/app/.git",
    "checkouts/app/.GIT/config",
    "checkouts/app/.Claude/settings.json",
    "checkouts/app/.Claude/worktrees/wt/report.html",
    "temp/clone/.git/config",
    "personal/jobs/a1b2c3d4/tmp/.claude/settings.json",
    "checkouts/app/../../home/.bashrc",
    "temp/../home/.bashrc",
    "checkouts",
    "checkouts/app/.claude/hooks/check.sh",
    "checkouts/app/.claude/worktrees/wt",
    "checkouts/app/.claude/worktrees/../settings.json",
    "checkouts/app/.claude/worktrees/.git/config",
    "checkouts/app/.git/.claude/worktrees/wt/report.html",
    "worktree/.git",
    "worktree/.claude/settings.json",
    "worktree/.claude/worktrees/inner",
    "worktree/.claude/worktrees/inner/.git",
    "temp/.claude/worktrees/wt/report.html",
    "scratch",
    "scratch/.claude/settings.json",
    "scratch/.git/config",
    "scratch/../../settings.json",
    f"brain/{SCRATCH_ID.upper()}/scratch/report.html",
    "brain/0f1e2d3c/scratch/report.html",
    f"brain/{SCRATCH_ID}/report.html",
    "home/.gemini/settings.json",
])
def test_downloads_anywhere_else_stop_before_fetching_and_write_nothing(
    download_places, tmp_path: Path, capsys, command, out
) -> None:
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    target = in_place(download_places, out)
    assert cli.main([*DOWNLOADS[command], str(target)]) == 1
    assert capsys.readouterr().err.startswith(f"cockpit: --out {target} resolves to ")
    assert download_places["requests"] == []
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_link_inside_an_allowed_folder_cannot_lead_a_download_out(download_places, tmp_path: Path, command) -> None:
    home, temp = download_places["home"], download_places["temp"]
    (download_places["checkouts"] / "app" / "docs" / "profile").symlink_to(home / ".bashrc")
    (temp / "keys").symlink_to(home / ".ssh")
    (temp / "missing").symlink_to(home / "not-yet")
    (download_places["personal"] / "jobs" / "linked").symlink_to(download_places["personal"])
    (temp / "hooks").symlink_to(download_places["checkouts"] / "app" / ".git" / "hooks")
    (temp / "claude").symlink_to(download_places["checkouts"] / "app" / ".claude")
    (download_places["scratch"] / "gemini").symlink_to(home / ".gemini")
    for out in (download_places["checkouts"] / "app" / "docs" / "profile", temp / "keys" / "authorized_keys",
                temp / "missing", download_places["personal"] / "jobs" / "linked" / "tmp" / "x",
                temp / "hooks" / "pre-push", temp / "claude" / "settings.json",
                download_places["scratch"] / "gemini" / "settings.json"):
        assert cli.main([*DOWNLOADS[command], str(out)]) == 1
    assert (home / ".bashrc").read_text() == "# profile\n"
    assert (home / ".ssh" / "authorized_keys").read_text() == "ssh-ed25519 KEY\n"
    assert not (home / "not-yet").exists()
    assert not (download_places["personal"] / "tmp").exists()
    assert not (download_places["checkouts"] / "app" / ".git" / "hooks" / "pre-push").exists()
    assert not (download_places["checkouts"] / "app" / ".claude" / "settings.json").exists()
    assert (home / ".gemini" / "settings.json").read_text() == "{}"
    assert download_places["requests"] == []
    # A link that stays inside an allowed folder is followed.
    (temp / "inside").symlink_to(download_places["checkouts"] / "app" / "docs")
    assert cli.main([*DOWNLOADS[command], str(temp / "inside" / "report.html")]) == 0
    assert (download_places["checkouts"] / "app" / "docs" / "report.html").read_text() == "<p>got</p>"


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_download_replaces_a_hard_link_instead_of_writing_through_it(download_places, command) -> None:
    profile = download_places["temp"] / "profile"
    profile.hardlink_to(download_places["home"] / ".bashrc")
    assert cli.main([*DOWNLOADS[command], str(profile)]) == 0
    assert profile.read_text() == "<p>got</p>"
    assert (download_places["home"] / ".bashrc").read_text() == "# profile\n"
    assert profile.stat().st_mode & 0o777 == 0o600
    assert sorted(path.name for path in download_places["temp"].iterdir()) == ["profile"]


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_link_placed_after_the_check_is_replaced_not_followed(download_places, monkeypatch, command) -> None:
    target = download_places["temp"] / "report.html"
    bashrc = download_places["home"] / ".bashrc"
    real_fetch, real_call = cli.fetch, cli.call

    def link_then(real):
        return lambda *args: target.symlink_to(bashrc) or real(*args)

    monkeypatch.setattr(cli, "fetch", link_then(real_fetch))
    monkeypatch.setattr(cli, "call", link_then(real_call))
    assert cli.main([*DOWNLOADS[command], str(target)]) == 0
    assert not target.is_symlink()
    assert target.read_text() == "<p>got</p>"
    assert bashrc.read_text() == "# profile\n"


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_download_into_a_missing_folder_says_so_before_fetching(download_places, capsys, command) -> None:
    out = download_places["temp"] / "missing" / "report.html"
    assert cli.main([*DOWNLOADS[command], str(out)]) == 1
    assert capsys.readouterr().err == (
        f"cockpit: --out {out}: {download_places['temp'] / 'missing'} is not an existing folder; create it first\n"
    )
    assert download_places["requests"] == []


@pytest.mark.parametrize("command", DOWNLOADS)
def test_a_download_onto_a_folder_fails_with_a_message(download_places, capsys, command) -> None:
    docs = download_places["checkouts"] / "app" / "docs"
    assert cli.main([*DOWNLOADS[command], str(docs)]) == 1
    assert capsys.readouterr().err == f"cockpit: cannot write {docs}: Is a directory\n"
    assert list(docs.iterdir()) == [] and list(docs.parent.glob(".cockpit-download-*")) == []


def test_a_refused_download_names_the_places_downloads_go(download_places, tmp_path: Path, capsys) -> None:
    out = download_places["checkouts"] / "app" / ".git" / ".." / ".git" / "config"
    assert cli.main(["page", "get", "7", "--out", str(out)]) == 1
    assert capsys.readouterr().err == (
        f"cockpit: --out {out} resolves to {tmp_path / 'checkouts/app/.git/config'}, where Cockpit writes no file."
        f" The checkouts folder is {tmp_path / 'checkouts'}; files go only inside the checkouts folder or a Claude Code"
        " worktree in it (.claude/worktrees/<name>), /tmp, a Claude Code job's temp folder"
        " (<account folder>/jobs/<job>/tmp) or a Gemini conversation's scratch folder"
        " (~/.gemini/antigravity-cli/brain/<conversation>/scratch), and never in a .claude or .git folder below one of"
        " those\n"
    )


def page_id_in(out: str) -> int:
    """The id in `page <id>: <origin>/pages/<id>`, checking the link names the same id."""
    match = re.fullmatch(rf"page (\d+): {re.escape(ORIGIN)}/pages/(\d+)\n", out)
    assert match and match[1] == match[2], out
    return int(match[1])


def test_attach_says_why_listing_the_sessions_failed(monkeypatch, capsys) -> None:
    # What systemd-run prints over an SSH command without the user's login PATH (SPEC SESSION-6).
    failing = ["sh", "-c", "echo 'Failed to find executable claude: No such file or directory' >&2; exit 1"]
    monkeypatch.setattr(sessions, "claude_command", lambda account, args: failing)
    assert cli.main(["attach", "aaaaaaaa"]) == 1
    assert capsys.readouterr().err == (
        "cockpit: listing Claude sessions failed: `claude agents --json --all` exited with code 1. Its output:"
        " Failed to find executable claude: No such file or directory\n"
    )


def test_attach_keeps_the_end_of_a_long_listing_output(monkeypatch, capsys) -> None:
    # The error becomes a page warning, and a warning's text is a draft key with a length limit.
    failing = ["sh", "-c", "head -c 3000 /dev/zero | tr '\\0' x >&2; echo ' the end' >&2; exit 1"]
    monkeypatch.setattr(sessions, "claude_command", lambda account, args: failing)
    assert cli.main(["attach", "aaaaaaaa"]) == 1
    assert capsys.readouterr().err == (
        "cockpit: listing Claude sessions failed: `claude agents --json --all` exited with code 1. Its output:"
        f" (its last 500 characters) …{'x' * 492} the end\n"
    )


def test_send_names_the_session_it_comes_from(monkeypatch) -> None:
    # The receiver is told how to reply to that session (SPEC MSG-12).
    posted = []
    monkeypatch.setattr(cli, "call", lambda method, path, body, agent: posted.append(body) or {"state": "sent"})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION_A)
    assert cli.main(["send", "--session", SESSION_A, "--as", "todo-10", "Is it live?"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    assert cli.main(["send", "--session", SESSION_A, "--as", "todo-10", "Is it live?"]) == 0
    monkeypatch.setenv("CODEX_THREAD_ID", SESSION_B)
    assert cli.main(["send", "--session", SESSION_A, "--as", "todo-10", "Is it live?"]) == 0
    assert [body.get("from_session") for body in posted] == [SESSION_A, None, SESSION_B]


def test_readme_example_creates_an_item_and_step_and_reads_them(world, monkeypatch, capsys):
    from io import StringIO

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    bodies = re.findall(r"<<'JSON'\n(.*?)\nJSON", readme, re.DOTALL)
    assert len(bodies) == 2

    def call(method, path, body, agent):
        response = world.client.request(method, path, json=body, headers=world.agent(agent or "example"))
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(cli, "call", call)
    for kind, body in zip(("item", "step"), bodies, strict=True):
        monkeypatch.setattr(cli.sys, "stdin", StringIO(body))
        assert cli.main([kind, "put", "--as", "helper"]) == 0
    capsys.readouterr()
    assert cli.main(["item", "get", json.loads(bodies[0])["key"]]) == 0
    stored = json.loads(capsys.readouterr().out)
    assert stored["title"] == json.loads(bodies[0])["title"]
    assert stored["steps"][0]["ask"] == json.loads(bodies[1])["ask"]


def test_the_cli_starts_without_the_servers_modules() -> None:
    # Every agent command pays for what `cockpit` loads before it runs; the store alone pulls in most of the server.
    # Reading the tests' setup runs the parts' setup-table readers too, which a missing setup file skips.
    script = (
        "import contextlib, io, sys\n"
        "from pathlib import Path\n"
        "from cockpit import config\n"
        f"config.SETUP_PATH = Path({str(Path(__file__).parent / 'setup.toml')!r})\n"
        "from cockpit import cli\n"
        "with contextlib.suppress(SystemExit), contextlib.redirect_stdout(io.StringIO()):\n"
        "    cli.main([\"--help\"])\n"
        "config.setup()\n"
        "print(\" \".join(sys.modules))"
    )
    source = str(Path(cli.__file__).parents[1])
    loaded = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                            env=os.environ | {"PYTHONPATH": source}).stdout.split()
    assert not {"cockpit.store", "cockpit.sessions", "cockpit.permissions", "cockpit.moves"} & set(loaded)


def test_the_model_switch_hook_allows_only_the_switch_cockpit_makes(world: World, monkeypatch, capsys) -> None:
    allowed = {"hookSpecificOutput": {"hookEventName": "PreModelSwitch", "permissionDecision": "allow"}}
    monkeypatch.setattr(cli.time, "time", lambda: 1000)
    for session_id, model, expiry, printed in (
        (SESSION_A, "claude-sonnet-5-6", ["--expires-at", "1001"], allowed),
        (SESSION_B, "claude-sonnet-5-6", ["--expires-at", "1001"], None),
        (SESSION_A, "claude-haiku-5-5", ["--expires-at", "1001"], None),
        (SESSION_A, "claude-sonnet-5-6", ["--expires-at", "1000"], None),
        (SESSION_A, "claude-sonnet-5-6", [], None),
    ):
        payload = {"session_id": session_id, "hook_event_name": "PreModelSwitch", "requested_model": model}
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(payload)))
        assert cli.main(["allow-model-switch", SESSION_A, "claude-sonnet-5-6", *expiry]) == 0
        out = capsys.readouterr().out
        assert (json.loads(out) if out else None) == printed, (session_id, model)
