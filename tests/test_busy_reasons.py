import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from cockpit.sessions import running_commands
from tests.conftest import SESSION_A, SESSION_B, make_session
from tests.test_api import agent_client, put_item, put_step, state_item


def test_a_rate_limited_agent_waits_with_a_reason_instead_of_looking_busy(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    world.cache.sessions = [replace(make_session(SESSION_A, 99), detail="API Error 429: rate_limit_error",
                                    updated_at=datetime.now(UTC).isoformat())]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["activity"]) == ("waiting", "blocked", "Claude rate limit")
    worker = replace(make_session(SESSION_B, 100, state="working"), tempo="active")
    world.cache.sessions.append(worker)
    put_item(world, sessions=[SESSION_A, SESSION_B])
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["activity"]) == ("busy", "Working now")


def test_a_terminal_dialog_has_an_approval_reason(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    world.cache.sessions = [replace(make_session(SESSION_A, 99, state="working"), tempo="blocked", job_state="working")]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["activity"]) == ("waiting", "Waiting for approval")


def test_a_provider_limit_stays_visible_with_a_background_command(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    world.cache.sessions = [replace(make_session(SESSION_A, 99), status="busy", tempo="blocked",
                                    job_state="blocked", in_flight=["local_bash"],
                                    detail="API Error 429: rate_limit_error")]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["activity"]) == ("waiting", "blocked", "Claude rate limit")
    # Another agent's command left running keeps the limit visible: no model is at work.
    world.cache.sessions.append(replace(make_session(SESSION_B, 100, state="done"), status="busy",
                                        in_flight=["local_bash"]))
    put_item(world, sessions=[SESSION_A, SESSION_B])
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["activity"]) == ("waiting", "blocked", "Claude rate limit")
    # A subagent another agent started is a model at work, which keeps the task busy.
    world.cache.sessions[1] = replace(world.cache.sessions[1], in_flight=["local_agent"])
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["activity"]) == ("busy", "Background work")


def test_a_command_left_running_waits_and_names_the_command(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    started = (datetime.now(UTC) - timedelta(hours=23, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    polling = replace(make_session(SESSION_A, 99, state="done"), status="busy", tempo="idle", in_flight=["local_bash"],
                      commands=[{"command": "bash wait-key.sh", "started_at": started}])
    world.cache.sessions = [polling]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["activity"]) == ("waiting", "command", "Waits on a command")
    assert shown["tip"] == "agent “session 1111” waits on a background command"
    assert shown["command"] == "bash wait-key.sh, started 23 h ago"
    # Tabs from before this field existed save `why` offline and blank only fields named `command`.
    assert shown["why"] == ""
    assert shown["stalled_since"] is None
    # The session's own line, which the account-move log writes, keeps the command text out.
    assert polling.busy_with == ["a background command or Monitor"]
    # A command's Markdown-like marks stay as typed.
    world.cache.sessions = [replace(polling, commands=[{"command": "pytest tests/test_*.py", "started_at": started}])]
    assert state_item(world, item["id"])["command"] == "pytest tests/test_*.py, started 23 h ago"
    # A command Cockpit cannot read (another platform) still waits, without naming it.
    world.cache.sessions = [replace(polling, commands=[])]
    shown = state_item(world, item["id"])
    assert (shown["wait"], shown["why"], shown["command"]) == ("command", "", "") and shown["tip"].endswith("waits on a background command")
    # A turn under way beside the command is work again.
    world.cache.sessions = [replace(polling, state="working", tempo="active")]
    assert state_item(world, item["id"])["group"] == "busy"


def test_each_command_shows_its_own_age_and_the_oldest_names_its_agent(world):
    item = put_item(world, stage="building", sessions=[SESSION_A, SESSION_B])
    def ago(hours: int) -> str:
        return (datetime.now(UTC) - timedelta(hours=hours, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    waiting = dict(status="busy", tempo="idle", in_flight=["local_bash"])
    world.cache.sessions = [
        replace(make_session(SESSION_A, 99, state="done"), **waiting,
                commands=[{"command": "bash serve.sh", "started_at": ago(2)}]),
        replace(make_session(SESSION_B, 100, state="done"), **waiting,
                commands=[{"command": "bash wait-key.sh", "started_at": ago(23)}]),
    ]
    shown = state_item(world, item["id"])
    assert shown["command"] == "bash wait-key.sh, started 23 h ago\nbash serve.sh, started 2 h ago"
    assert shown["tip"] == "agent “session 2222” waits on a background command"


def test_a_command_it_cannot_read_names_the_agent_that_waits_not_an_idle_one(world):
    item = put_item(world, stage="building", sessions=[SESSION_A, SESSION_B])
    world.cache.sessions = [
        replace(make_session(SESSION_A, 99, state="done"), tempo="idle"),
        replace(make_session(SESSION_B, 100, state="done"), status="busy", tempo="idle", in_flight=["monitor_mcp"],
                commands=[]),
    ]
    shown = state_item(world, item["id"])
    assert (shown["wait"], shown["why"], shown["command"]) == ("command", "", "")
    assert shown["tip"] == "agent “session 2222” waits on a background command"


def test_an_agent_reading_the_state_gets_no_command_lines(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    started = (datetime.now(UTC) - timedelta(hours=2, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.cache.sessions = [
        replace(make_session(SESSION_A, 99, state="done"), status="busy", tempo="idle", in_flight=["local_bash"],
                commands=[{"command": "deploy --key private-value", "started_at": started}]),
    ]
    assert state_item(world, item["id"])["command"] == "deploy --key private-value, started 2 h ago"
    for headers in (world.agent(), world.agent() | {"x-cockpit-sync": "1"}):
        response = agent_client(world).get("/api/state", headers=headers)
        assert response.status_code == 200
        [shown] = [each for each in response.json()["items"] if each["id"] == item["id"]]
        assert (shown["wait"], shown["why"], shown["command"]) == ("command", "", "")
        assert "private-value" not in response.text


def test_a_just_finished_agent_waits_before_the_stall_threshold(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    world.cache.sessions = [replace(make_session(SESSION_A, 99, state="done"),
                                    updated_at=datetime.now(UTC).isoformat())]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["activity"], shown["stalled_since"]) == (
        "waiting", "stuck", "Agent idle", None)
    assert "is idle" in shown["tip"]


def test_snoozed_decisions_and_results_keep_idle_work_out_of_busy(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    world.cache.sessions = [make_session(SESSION_A, None, state="stopped")]
    for need in ("decide", "read:result"):
        step = put_step(world, item_key=item["key"], need=need)["step"]
        until = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        response = world.client.post(f"/api/steps/{step['id']}/snooze", json={"until": until}, headers=world.user())
        assert response.status_code == 200
        shown = state_item(world, item["id"])
        assert (shown["group"], shown["wait"], shown["tip_at"]) == ("waiting", "snoozed", until)
        assert shown["stalled_since"] is None
        world.client.post(f"/api/steps/{step['id']}/dismiss", json={}, headers=world.user())


def test_a_timer_preserves_its_process_but_waits_until_work_starts(world):
    item = put_item(world, stage="building", sessions=[SESSION_A])
    until = (datetime.now(UTC) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    put_item(world, waiting_on=[{"kind": "agent", "who": SESSION_A, "until": until, "why": "check the upload"}])
    resting = replace(make_session(SESSION_A, 99, state="working"), tempo="idle", job_state="working",
                      status="idle", in_flight=["session_cron"])
    world.cache.sessions = [resting]
    shown = state_item(world, item["id"])
    assert (shown["group"], shown["wait"], shown["tip_at"], shown["activity"]) == (
        "waiting", "resumes", until, "Agent idle")
    assert shown["stalled_since"] is None
    assert not resting.turn_over
    world.cache.sessions = [replace(resting, status="busy", tempo="active")]
    assert state_item(world, item["id"])["group"] == "busy"
    # A command running alongside its timer waits too: the agent's set time still says when work picks up.
    world.cache.sessions = [replace(resting, status="busy", in_flight=["session_cron", "local_bash"])]
    assert state_item(world, item["id"])["wait"] == "resumes"


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_the_command_reader_finds_bash_tool_commands_among_the_children():
    tool = subprocess.Popen(["/bin/bash", "-c",
                             "source /tmp/shell-snapshots/snap.sh 2>/dev/null; true && eval 'sleep 30 # wait for key' < /dev/null && pwd -P"])
    other = subprocess.Popen(["sleep", "30"])
    try:
        found = running_commands(os.getpid())
    finally:
        tool.kill()
        other.kill()
    assert [entry["command"] for entry in found] == ["sleep 30 # wait for key"]
    started = datetime.fromisoformat(found[0]["started_at"])
    assert abs((datetime.now(UTC) - started).total_seconds()) < 60
