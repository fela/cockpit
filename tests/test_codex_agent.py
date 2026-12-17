from __future__ import annotations

import dataclasses
import io
import json
import queue
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from cockpit import codex_agent, config, db, delivery, offload, parts, questions, sweeper
from cockpit.codex_agent import AppServer, CodexAgent, CodexError, ProviderSessions
from tests.conftest import SESSION_B


class FakeRpc:
    def __init__(self, agent):
        self.agent = agent
        self.calls = []
        self.writes = []
        self.process = SimpleNamespace(pid=999)
        self.connected = True
        self.updated = False
        self.closed = 0

    def outdated(self):
        return self.updated

    def start(self):
        if not self.connected:
            self.process = SimpleNamespace(pid=999)
            self.connected = True
        return self.process

    def is_connected(self, process):
        return self.connected and process is self.process

    def request_on(self, process, method, params):
        if not self.is_connected(process):
            raise CodexError("Codex app-server disconnected")
        return self.request(method, params)

    def close(self):
        self.closed += 1
        self.updated = False
        self.connected = False
        self.agent.event({"method": "cockpit/disconnected", "params": {"reason": ""}})

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "thread/start":
            return {"thread": {"id": SESSION_B}, "serviceTier": params.get("serviceTier")}
        if method == "thread/resume":
            return {"serviceTier": params.get("serviceTier")}
        if method == "turn/start":
            self.agent.event({"method": "turn/started", "params": {"threadId": params["threadId"], "turn": {"id": "turn1"}}})
            return {"turn": {"id": "turn1"}}
        if method == "turn/interrupt":
            self.agent.event({"method": "turn/completed", "params": {"threadId": params["threadId"],
                                                                       "turn": {"id": "turn1", "status": "interrupted"}}})
        return {}

    def write(self, message):
        self.writes.append(message)


@pytest.fixture
def agent(world, monkeypatch):
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, providers=("claude", "codex")))
    agent = CodexAgent(world.db_path)
    agent.rpc = FakeRpc(agent)
    world.deliverer.codex = agent
    world.deliverer.default_provider = "codex"
    world.deliverer.enabled_providers = ("claude", "codex")
    return agent


def finish(agent, text="All done", status="completed"):
    agent.event({"method": "item/completed", "params": {"threadId": SESSION_B,
                 "item": {"id": "reply", "type": "agentMessage", "text": text}}})
    agent.event({"method": "turn/completed", "params": {"threadId": SESSION_B,
                 "turn": {"id": "turn1", "status": status}}})


def test_codex_messages_use_the_shared_queue_and_keep_thread_identity(world, agent):
    response = world.client.post("/api/messages", json={"text": "Do some work", "target": {
        "new_cwd": str(world.checkout), "provider": "codex"}}, headers=world.user())
    assert response.status_code == 200
    message_id = response.json()["id"]
    sent = world.client.get(f"/api/messages/{message_id}").json()
    assert (sent["state"], sent["session_id"], sent["via"]) == ("sent", SESSION_B, "new")
    assert world.runner.calls == []
    assert agent.lookup(SESSION_B).working_now
    queued = world.client.post("/api/messages", json={"text": "Follow up", "target": {"session_id": SESSION_B}},
                               headers=world.user()).json()
    assert world.client.get(f"/api/messages/{queued['id']}").json()["waits_since"]
    finish(agent)
    conn = db.connect(world.db_path)
    try:
        assert delivery.waiting_due(conn, agent.sessions(), datetime.now(UTC)) == [queued["id"]]
        assert conn.execute("SELECT reply FROM session_turns WHERE session_id = ?", (SESSION_B,)).fetchone()[0] == "All done"
    finally:
        conn.close()
    world.deliverer.send(queued["id"])
    assert world.client.get(f"/api/messages/{queued['id']}").json()["state"] == "sent"
    assert sum(method == "thread/start" for method, _ in agent.rpc.calls) == 1


def test_sweeper_leaves_limited_claude_reuses_codex_and_returns_to_opus(world, agent, monkeypatch):
    available = {"claude": True, "codex": True}
    monkeypatch.setattr(parts, "provider_availability", lambda conn, now: available)
    world.deliverer.short_id_to_uuid = lambda account, short_id: "new-opus-session"
    first = world.client.post("/api/update", headers=world.user()).json()
    assert first["provider"] == "claude"  # delivery's default provider is Codex in this fixture
    assert world.runner.calls[-1][0][2:6] == ["--model", config.MAIN_MODEL, "--effort", "high"]
    monkeypatch.setattr(sweeper.sessions, "last_answer", lambda sid, since: (since, False) if sid == "new-opus-session" else None)
    monkeypatch.setattr(sweeper.sessions, "limit_stop", lambda sid: object())
    available["claude"] = False
    fallback = world.client.post("/api/update", headers=world.user()).json()
    assert fallback["provider"] == "codex" and fallback["session_id"] is None
    start = next(params for method, params in agent.rpc.calls if method == "thread/start")
    assert start["model"] == "gpt-6.3-astra" and start["serviceTier"] == "default"
    assert start["config"]["model_reasoning_effort"] == "high"
    world.cache.sessions = agent.sessions()
    # Provider recovery cannot replace a sweep that is still starting or running.
    available["claude"] = True
    assert world.client.post("/api/update", headers=world.user()).status_code == 409
    available["claude"] = False
    finish(agent)
    monkeypatch.setattr(sweeper.sessions, "last_answer", lambda sid, since: None)
    started = world.client.post("/api/sweeps/start", json={"reorder": False}, headers=world.agent()).json()
    world.client.post("/api/sweeps/finish", json={"sweep_id": started["id"], "summary": "done", "error": ""},
                      headers=world.agent())
    resumed = world.client.post("/api/update", headers=world.user()).json()
    assert resumed["provider"] == "codex" and resumed["session_id"] == SESSION_B
    assert sum(method == "thread/start" for method, _ in agent.rpc.calls) == 1
    finish(agent)
    started = world.client.post("/api/sweeps/start", json={"reorder": False}, headers=world.agent()).json()
    world.client.post("/api/sweeps/finish", json={"sweep_id": started["id"], "summary": "done", "error": ""},
                      headers=world.agent())
    available["claude"] = True
    recovered = world.client.post("/api/update", headers=world.user()).json()
    assert recovered["provider"] == "claude" and recovered["session_id"] is None
    assert world.runner.calls[-1][0][2:6] == ["--model", config.MAIN_MODEL, "--effort", "high"]


@pytest.mark.parametrize("model,usable", [("gpt-6.3-astra", True), ("gpt-6.2-sol", False)])
def test_codex_sweeper_validates_its_own_model(world, agent, model, usable):
    sid = agent.start(world.checkout, "Cockpit sweep", "hello", model, "high", "standard")
    conn = db.connect(world.db_path)
    try:
        exists = sweeper.resumable(conn, agent.owns, lambda sid: config.MAIN_MODEL)
        assert exists(sid) is usable
    finally:
        conn.close()


def test_a_new_codex_session_runs_on_the_model_and_effort_the_user_picked(world, agent):
    # SPEC SESSION-22: the picks reach the thread, and a resume after a restart keeps them.
    response = world.client.post("/api/messages", json={"text": "hello", "target": {
        "new_cwd": str(world.checkout), "provider": "codex", "model": "gpt-6-luna", "effort": "low"}}, headers=world.user())
    assert response.status_code == 200
    [started] = [params for method, params in agent.rpc.calls if method == "thread/start"]
    assert started["model"] == "gpt-6-luna" and started["config"] == {
        "sandbox_workspace_write": {"network_access": True}, "model_reasoning_effort": "low"}
    # The cockpit CLI, gh and git fetch reach the network without an approval card.
    assert started["sandbox"] == "workspace-write" and started["approvalPolicy"] == "on-request"
    finish(agent)
    restarted = CodexAgent(world.db_path)
    restarted.rpc = FakeRpc(restarted)
    restarted.send(SESSION_B, "continue")
    method, resumed = restarted.rpc.calls[0]
    assert method == "thread/resume" and resumed["model"] == "gpt-6-luna"
    # SPEC SESSION-35: the resume asks for no history, whose size would otherwise grow with the thread.
    assert resumed["excludeTurns"] is True
    assert resumed["config"] == {"sandbox_workspace_write": {"network_access": True}, "model_reasoning_effort": "low"}
    assert resumed["sandbox"] == "workspace-write" and resumed["approvalPolicy"] == "on-request"
    assert started["approvalsReviewer"] == resumed["approvalsReviewer"] == "auto_review"


def test_a_codex_thread_may_write_the_offload_tools_folder_when_the_setup_names_a_host(world, agent, monkeypatch, tmp_path):
    # SPEC BG-29: `cockpit-offload` keeps its locks and SSH connection outside the thread's folder.
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, offload=config.Offload(host="box", repos=())))
    monkeypatch.setattr(offload, "CONTROL_DIR", tmp_path / "cache" / "cockpit-offload")
    agent.start(world.checkout, "Tests", "hello", "gpt-6.2-sol", "low", "standard")
    finish(agent)
    restarted = CodexAgent(world.db_path)
    restarted.rpc = FakeRpc(restarted)
    restarted.send(SESSION_B, "continue")
    sent = [params for method, params in agent.rpc.calls + restarted.rpc.calls if method in ("thread/start", "thread/resume")]
    assert [params["config"]["sandbox_workspace_write"] for params in sent] == 2 * [
        {"network_access": True, "writable_roots": [str(offload.CONTROL_DIR)]}]
    assert offload.CONTROL_DIR.is_dir()


def test_a_codex_thread_starts_without_the_offload_tools_folder_when_it_cannot_be_made(
        world, agent, monkeypatch, tmp_path, caplog):
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, offload=config.Offload(host="box", repos=())))
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(offload, "CONTROL_DIR", blocker / "cockpit-offload")
    agent.start(world.checkout, "Tests", "hello", "gpt-6.2-sol", "low", "standard")
    [started] = [params for method, params in agent.rpc.calls if method == "thread/start"]
    assert started["config"]["sandbox_workspace_write"] == {"network_access": True}
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        f"Could not make {offload.CONTROL_DIR}, so Codex threads start without the offload tool's folder"]


# Ultrafast is offered on Sol, not on Astra, Codex's default.
@pytest.mark.parametrize(("speed", "tier", "model"), [("standard", "default", None), ("fast", "priority", None),
                                                      ("ultrafast", "ultrafast", "gpt-6.2-sol")])
def test_codex_speed_reaches_start_and_survives_restart(world, agent, speed, tier, model):
    response = world.client.post("/api/messages", json={"text": "hello", "target": {
        "new_cwd": str(world.checkout), "provider": "codex", "model": model, "speed": speed}}, headers=world.user())
    assert response.status_code == 200, response.text
    [started] = [params for method, params in agent.rpc.calls if method == "thread/start"]
    assert started["serviceTier"] == tier
    assert started["model"] == (model or "gpt-6.3-astra")
    conn = db.connect(world.db_path)
    try:
        chosen = conn.execute("SELECT model, speed FROM codex_threads WHERE session_id = ?", (SESSION_B,)).fetchone()
        assert tuple(chosen) == (started["model"], speed)
    finally:
        conn.close()
    finish(agent)
    restarted = CodexAgent(world.db_path)
    restarted.rpc = FakeRpc(restarted)
    restarted.send(SESSION_B, "continue")
    assert restarted.rpc.calls[0][1]["serviceTier"] == tier
    assert restarted.rpc.calls[0][1]["model"] == started["model"]
    if speed != "standard":
        assert started["config"]["features"]["fast_mode"] is True
    if speed == "ultrafast":
        assert started["config"]["features"]["ultrafast_mode"] is True


@pytest.mark.parametrize(("provider", "model", "speed"), [
    ("claude", "claude-opus-5-5", "fast"),
    ("codex", "gpt-6-luna", "ultrafast"),
    ("codex", "gpt-6.1-terra", "ultrafast"),
    ("codex", "gpt-6.2-sol", "turbo"),
])
def test_speed_is_validated_for_the_provider_and_model(world, agent, provider, model, speed):
    response = world.client.post("/api/messages", json={"text": "hello", "target": {
        "new_cwd": str(world.checkout), "provider": provider, "model": model, "speed": speed}}, headers=world.user())
    assert response.status_code == 400 and "offers no speed" in response.json()["detail"]
    assert not agent.rpc.calls


def test_speed_picked_on_add_reaches_the_first_session(world, agent):
    added = world.client.post("/api/items/add", json={"text": "Try Sol Ultrafast", "part": None, "pinned": False,
        "provider": "codex", "model": "gpt-6.2-sol", "speed": "ultrafast"}, headers=world.user())
    assert added.status_code == 200, added.text
    sent = world.client.post("/api/messages", json={"text": "start", "target": {
        "item_id": added.json()["id"], "new_cwd": str(world.checkout)}}, headers=world.user())
    assert sent.status_code == 200, sent.text
    [started] = [params for method, params in agent.rpc.calls if method == "thread/start"]
    assert started["serviceTier"] == "ultrafast"


def test_codex_dropping_requested_speed_fails_before_sending_a_prompt(world, agent):
    request = agent.rpc.request

    def drops_speed(method, params):
        result = request(method, params)
        if method in ("thread/start", "thread/resume"):
            result["serviceTier"] = None
        return result

    agent.rpc.request = drops_speed
    response = world.client.post("/api/messages", json={"text": "hello", "target": {
        "new_cwd": str(world.checkout), "provider": "codex", "model": "gpt-6.2-sol", "speed": "ultrafast"}},
        headers=world.user())
    message = world.client.get(f"/api/messages/{response.json()['id']}").json()
    assert message["state"] == "failed" and "did not apply ultrafast" in message["detail"]
    assert message["session_id"] == SESSION_B
    assert not any(method == "turn/start" for method, _ in agent.rpc.calls)
    with pytest.raises(CodexError, match="did not apply ultrafast"):
        restarted = CodexAgent(world.db_path)
        restarted.rpc = FakeRpc(restarted)
        restarted.rpc.request = drops_speed
        restarted.send(SESSION_B, "continue")


def test_saved_threads_resume_after_restart_and_send_now_interrupts(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    restarted = CodexAgent(world.db_path)
    restarted.rpc = FakeRpc(restarted)
    assert restarted.owns(SESSION_B)
    assert not restarted.lookup(SESSION_B).alive
    restarted.send(SESSION_B, "continue")
    assert restarted.rpc.calls[0][0] == "thread/resume"
    restarted.send(SESSION_B, "new direction", restart=True)
    assert [m for m, _ in restarted.rpc.calls][-2:] == ["turn/interrupt", "turn/start"]


def test_an_update_restarts_the_app_server_once_no_turn_needs_it(world, agent):
    # SPEC SESSION-15: new threads and messages run on the Codex version installed, not the one Cockpit started.
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.rpc.updated = True
    with pytest.raises(CodexError, match="still working"):
        agent.send(SESSION_B, "too soon")
    assert agent.rpc.closed == 0
    finish(agent)
    agent.send(SESSION_B, "continue")
    assert agent.rpc.closed == 1
    assert [m for m, _ in agent.rpc.calls][-2:] == ["thread/resume", "turn/start"]


def test_a_turn_cockpit_stopped_during_shows_failed_after_restart(world, agent):
    # the turn's state stays 'working' when Cockpit is killed before the disconnect event.
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    restarted = CodexAgent(world.db_path)
    restarted.rpc = FakeRpc(restarted)
    from cockpit.codex_agent import mark_interrupted

    conn = db.connect(world.db_path)
    try:
        mark_interrupted(conn)
    finally:
        conn.close()
    session = restarted.lookup(SESSION_B)
    assert session.state == "failed" and not session.alive
    assert "stopped during this turn" in session.detail


def test_approvals_require_the_user_and_are_bound_to_the_live_rpc_request(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event({"id": "approval1", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": SESSION_B, "turnId": "turn1", "itemId": "cmd1", "command": "git push"}})
    request = agent.requests()[0]
    url = f"/api/codex/requests/{request['id']}/answer"
    assert world.client.post(url, json={"decision": "accept"}, headers=world.agent()).status_code == 403
    assert world.client.post(url, json={"decision": "acceptForSession"}, headers=world.user()).status_code == 409
    assert world.client.post(url, json={"decision": "accept"}, headers=world.user()).status_code == 200
    assert agent.rpc.writes[-1] == {"id": "approval1", "result": {"decision": "accept"}}
    assert world.client.post(url, json={"decision": "accept"}, headers=world.user()).status_code == 409


def test_each_request_for_approval_and_its_answer_is_logged(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event({"id": "approval1", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": SESSION_B, "turnId": "turn1", "itemId": "cmd1", "command": "git push"}})
    command = agent.requests()[0]["id"]
    agent.answer(command, {"decision": "decline"})
    permissions = {"network": {"enabled": True}}
    agent.event({"id": 13, "method": "item/permissions/requestApproval", "params": {
        "threadId": SESSION_B, "permissions": permissions}})
    grant = agent.requests()[0]["id"]
    agent.answer(grant, {"decision": "accept"})
    conn = db.connect(world.db_path)
    try:
        logged = db.rows(conn.execute("SELECT actor, kind, data FROM events WHERE kind LIKE 'codex.%' ORDER BY id").fetchall())
    finally:
        conn.close()
    assert [(event["actor"], event["kind"], event["data"]) for event in logged] == [
        ("codex", "codex.requested", {"request": command, "session_id": SESSION_B,
                                      "method": "item/commandExecution/requestApproval", "call": '{"command": "git push"}'}),
        ("user", "codex.answered", {"request": command, "session_id": SESSION_B,
                                    "method": "item/commandExecution/requestApproval", "decision": "decline"}),
        ("codex", "codex.requested", {"request": grant, "session_id": SESSION_B, "method": "item/permissions/requestApproval",
                                      "call": '{"permissions": {"network": {"enabled": true}}}'}),
        ("user", "codex.answered", {"request": grant, "session_id": SESSION_B,
                                    "method": "item/permissions/requestApproval", "decision": "accept"}),
    ]
    assert world.client.get("/api/patterns?days=7").json()["permissions"]["codex_requests"] == 2


def test_auto_review_decides_escalations_and_each_verdict_is_logged(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    started = next(params for method, params in agent.rpc.calls if method == "thread/start")
    assert started["approvalsReviewer"] == "auto_review"
    agent.event({"method": "item/autoApprovalReview/completed", "params": {
        "threadId": SESSION_B, "reviewId": "r1", "action": {"type": "command", "command": "git commit -m x"},
        "review": {"status": "approved", "riskLevel": "low", "rationale": "commits inside the checkout"}}})
    conn = db.connect(world.db_path)
    try:
        logged = db.rows(conn.execute("SELECT actor, data FROM events WHERE kind = 'codex.reviewed'").fetchall())
    finally:
        conn.close()
    assert [(event["actor"], event["data"]) for event in logged] == [
        ("codex", {"session_id": SESSION_B, "status": "approved", "risk": "low", "rationale": "commits inside the checkout",
                   "action": '{"type": "command", "command": "git commit -m x"}'})]
    assert agent.requests() == []


def test_questions_and_permission_grants_do_not_expand_the_request(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event({"id": 12, "method": "item/tool/requestUserInput", "params": {
        "threadId": SESSION_B, "questions": [{"id": "choice", "question": "Which one?"}]}})
    key = agent.requests()[0]["id"]
    with pytest.raises(CodexError, match="every Codex question"):
        agent.answer(key, {"answers": {}})
    agent.answer(key, {"answers": {"choice": {"answers": ["A"]}}})
    assert agent.rpc.writes[-1]["result"] == {"answers": {"choice": {"answers": ["A"]}}}
    permissions = {"network": {"enabled": True}}
    agent.event({"id": 13, "method": "item/permissions/requestApproval", "params": {
        "threadId": SESSION_B, "permissions": permissions}})
    agent.answer(agent.requests()[0]["id"], {"decision": "accept", "permissions": {"filesystem": "everything"}})
    assert agent.rpc.writes[-1]["result"] == {"permissions": permissions, "scope": "turn"}


def test_disconnect_and_turn_end_clear_stale_approvals(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event({"id": 1, "method": "item/fileChange/requestApproval", "params": {"threadId": SESSION_B}})
    agent.event({"method": "serverRequest/resolved", "params": {"threadId": SESSION_B, "requestId": 1}})
    assert agent.requests() == []
    agent.event({"method": "cockpit/disconnected", "params": {"reason": ": Error: boom"}})
    session = agent.lookup(SESSION_B)
    assert session.state == "failed" and not session.alive
    assert session.detail == "Codex disconnected during this turn: Error: boom; check before continuing"
    with pytest.raises(CodexError, match="not owned"):
        agent.send("another-apps-thread", "hello")


def test_provider_cache_needs_no_claude_when_only_codex_is_enabled(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    cache = ProviderSessions(None, agent)
    listing = cache.snapshot(wait=False)
    assert [s.provider for s in listing.sessions] == ["codex"]
    assert not listing.failed and not listing.warnings


def test_turn_response_before_notification_is_already_busy(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    real_request = agent.rpc.request

    def response_first(method, params):
        if method == "turn/start":
            return {"turn": {"id": "turn2"}}
        return real_request(method, params)

    agent.rpc.request = response_first
    agent.send(SESSION_B, "continue")
    assert agent.lookup(SESSION_B).working_now
    with pytest.raises(CodexError, match="still working"):
        agent.send(SESSION_B, "must wait")


def test_fast_turn_completion_before_response_stays_done(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    real_request = agent.rpc.request

    def finish_first(method, params):
        result = real_request(method, params)
        if method == "turn/start":
            finish(agent)
        return result

    agent.rpc.request = finish_first
    agent.send(SESSION_B, "continue")
    assert not agent.lookup(SESSION_B).working_now


def test_failed_first_turn_retry_continues_the_created_thread(world, agent):
    real_request = agent.rpc.request

    def reject_turn(method, params):
        if method == "turn/start":
            raise CodexError("not signed in")
        return real_request(method, params)

    agent.rpc.request = reject_turn
    item = world.client.put("/api/items", json={"key": "note:codex-retry", "title": "Retry me"}, headers=world.agent())
    response = world.client.post("/api/messages", json={"text": "hello", "target": {
        "item_id": item.json()["id"], "new_cwd": str(world.checkout), "provider": "codex"}}, headers=world.user())
    message_id = response.json()["id"]
    failed = world.client.get(f"/api/messages/{message_id}").json()
    assert failed["state"] == "failed" and failed["session_id"] == SESSION_B
    agent.rpc.request = real_request
    world.client.post(f"/api/messages/{message_id}/retry", headers=world.user())
    assert world.client.get(f"/api/messages/{message_id}").json()["state"] == "sent"
    assert sum(m == "thread/start" for m, _ in agent.rpc.calls) == 1
    # The retry is still the thread's first prompt, so it carries the new session's context.
    [retried] = [params["input"][0]["text"] for m, params in agent.rpc.calls if m == "turn/start"]
    assert "hello" in retried and "Cockpit context: you are the session for item" in retried and "Retry me" in retried


def test_a_failed_state_write_before_the_turn_leaves_the_thread_free(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    real_save = agent._save

    def locked(session_id, **changes):
        raise db.sqlite3.OperationalError("database is locked")

    agent._save = locked
    with pytest.raises(db.sqlite3.OperationalError):
        agent.send(SESSION_B, "continue")
    agent._save = real_save
    agent.send(SESSION_B, "continue")
    assert [m for m, _ in agent.rpc.calls].count("turn/start") == 2


def test_two_turns_that_end_within_one_second_are_both_kept(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent, "First")
    agent.send(SESSION_B, "continue")
    finish(agent, "Second")
    conn = db.connect(world.db_path)
    try:
        replies = [row[0] for row in conn.execute("SELECT reply FROM session_turns WHERE session_id = ? ORDER BY id",
                                                  (SESSION_B,)).fetchall()]
    finally:
        conn.close()
    assert replies == ["First", "Second"]


def test_disabling_codex_does_not_reroute_its_thread_to_claude(world, agent):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    world.deliverer.codex = None
    response = world.client.post("/api/messages", json={"text": "continue", "target": {"session_id": SESSION_B}},
                                 headers=world.user())
    message = world.client.get(f"/api/messages/{response.json()['id']}").json()
    assert message["state"] == "failed" and "not enabled" in message["detail"]
    assert world.runner.calls == []


def test_a_question_before_the_last_codex_message_keeps_its_options_on_the_card(world, agent):
    agent.start(world.checkout, "Export", "Give me the choices", "gpt-6.2-sol", "high", "standard")
    agent.event({"method": "item/completed", "params": {"threadId": SESSION_B,
                 "item": {"id": "question", "type": "agentMessage", "text": "Which export format?"}}})
    finish(agent, "- CSV\n- JSON")

    with closing(db.connect(world.db_path)) as conn:
        questions.sync(conn, agent.sessions(), datetime.now(UTC))
        card = conn.execute("SELECT body FROM steps WHERE need LIKE ?", (f"question:{SESSION_B}:%",)).fetchone()
    assert card is not None
    assert card["body"] == "> Which export format?\n>\n> - CSV\n> - JSON"


def test_the_session_view_shows_a_codex_threads_conversation(world, agent, monkeypatch):
    # the sidebar's session view read only Claude transcripts, so a Codex session showed no conversation.
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    at = 1768471200000  # 2026-01-15T10:00:00Z
    prompt = ("Message from Sam via Cockpit:\nRun the tests\n---\nCockpit context: step 10"
              f"\n\nCockpit is your control plane. Your session UUID is {SESSION_B}.")
    newest_first = [
        {"startedAtMs": at + 4000, "item": {"type": "agentMessage", "text": "All **green**"}},
        {"startedAtMs": at + 3500, "item": {"type": "mcpToolCall", "id": "c3", "server": "linear", "tool": "get_issue",
                                            "arguments": {"id": "ENG-123"}, "status": "failed", "error": None,
                                            "result": {"content": [{"type": "text", "text": "not found"}]}}},
        {"startedAtMs": at + 3000, "item": {"type": "reasoning", "summary": [], "content": []}},
        {"startedAtMs": at + 2000, "item": {"type": "commandExecution", "id": "c2", "command": "pytest -q",
                                            "aggregatedOutput": "1 failed", "exitCode": 1, "status": "completed"}},
        {"startedAtMs": at + 1500, "item": {"type": "fileChange", "id": "c1", "status": "declined",
                                            "changes": [{"path": "src/b.py", "diff": "-y = 2", "kind": {"type": "delete"}}]}},
        {"startedAtMs": at + 1000, "item": {"type": "fileChange", "id": "c0", "status": "completed",
                                            "changes": [{"path": "src/a.py", "diff": "+x = 1", "kind": {"type": "add"}}]}},
        {"startedAtMs": at, "item": {"type": "userMessage", "content": [{"type": "text", "text": prompt}]}},
    ]
    pages = {None: (newest_first[:3], "next"), "next": (newest_first[3:], None)}
    request = agent.rpc.request

    def listing(method, params):
        if method != "thread/items/list":
            return request(method, params)
        assert (params["threadId"], params["sortDirection"]) == (SESSION_B, "desc")
        data, cursor = pages[params["cursor"]]
        return {"data": data, "nextCursor": cursor}

    monkeypatch.setattr(agent.rpc, "request", listing)
    log = world.client.get(f"/api/sessions/{SESSION_B}/log", headers=world.user()).json()
    assert [part["kind"] for part in log["parts"]] == ["instruction", "call", "call", "call", "call", "says"]
    first, edit, declined, command, tool, says = log["parts"]
    assert (first["author"], first["text"], first["at"]) == ("user", "Run the tests", "2026-01-15T10:00:00Z")
    assert (edit["tool_name"], edit["title"], edit["result"], edit["error"]) == ("Edit", "src/a.py", "+x = 1", False)
    # A change the user refused shows as refused, not as made; each call keeps Codex's id for the view's open state.
    assert (declined["result"], declined["error"]) == ("Declined; not run.\n\n-y = 2", True)
    assert (command["tool_name"], command["text"], command["result"], command["error"]) == ("Bash", "pytest -q", "1 failed", True)
    # A tool that reported its own failure has status "failed" and no error: it shows as failed.
    assert (tool["tool_name"], tool["text"], tool["error"]) == ("linear.get_issue", '{"id": "ENG-123"}', True)
    assert [edit["id"], declined["id"], command["id"], tool["id"]] == ["c0", "c1", "c2", "c3"]
    assert "<strong>green</strong>" in says["html"]


# What Codex's Node launcher prints when an update left its platform package out.
BROKEN_INSTALL_STDERR = """file:///usr/lib/node_modules/@openai/codex/bin/codex.js:107
    throw new Error(
    ^

\x1b[31mError: Missing optional dependency @openai/codex-linux-x64. Reinstall Codex: npm install -g @openai/codex@latest\x1b[0m
    at file:///usr/lib/node_modules/@openai/codex/bin/codex.js:107:11

Node.js v22.0.0
"""
BROKEN_INSTALL_REASON = ("Error: Missing optional dependency @openai/codex-linux-x64. "
                         "Reinstall Codex: npm install -g @openai/codex@latest")


# More than a pipe holds: a launcher whose stderr is read only after it exits would block before it exits.
@pytest.mark.parametrize("noise_lines", [0, 20000])
def test_an_app_server_that_exits_says_why(tmp_path, noise_lines):
    noise = "warning: noise\n" * noise_lines
    executable = tmp_path / "fake-codex"
    executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write({noise + BROKEN_INSTALL_STDERR!r})\nsys.exit(1)\n")
    executable.chmod(0o700)
    events = []
    rpc = AppServer(str(executable), events.append)
    try:
        # The launcher can exit before, while or after Cockpit writes `initialize`; each way the error says why.
        with pytest.raises(CodexError, match=re.escape(f"Codex stopped while starting: {BROKEN_INSTALL_REASON}; no prompt was sent")):
            rpc.request("ping", {})
        rpc._reader.join(timeout=2)
        assert events[-1] == {"method": "cockpit/disconnected", "params": {"reason": ": " + BROKEN_INSTALL_REASON}}
    finally:
        rpc.close()


def fake_codex_answering_initialize(tmp_path, answer: str):
    """A Codex that answers `initialize` with `answer`, a Python expression over `msg`, and exits."""
    executable = tmp_path / "fake-codex"
    executable.write_text(f"#!{sys.executable}\n" + f'''import json, sys
msg = json.loads(sys.stdin.readline())
sys.stdout.write({answer})
sys.stdout.flush()
''')
    executable.chmod(0o700)
    return str(executable)


def test_an_app_server_that_refuses_initialize_and_exits_gives_its_error(tmp_path):
    answer = 'json.dumps({"id": msg["id"], "error": {"code": -32600, "message": "Codex is not signed in"}}) + "\\n"'
    rpc = AppServer(fake_codex_answering_initialize(tmp_path, answer), lambda event: None)
    try:
        with pytest.raises(CodexError, match="^Codex is not signed in$"):
            rpc.request("ping", {})
    finally:
        rpc.close()


def test_an_oversized_initialize_reply_says_why_codex_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr("cockpit.codex_agent.MESSAGE_MAX", 100)
    answer = 'json.dumps({"id": msg["id"], "result": {"text": "x" * 101}}) + "\\n"'
    rpc = AppServer(fake_codex_answering_initialize(tmp_path, answer), lambda event: None)
    try:
        with pytest.raises(CodexError, match=re.escape(
                "Codex stopped while starting: Codex app-server sent a message over 100 characters; no prompt was sent")):
            rpc.request("ping", {})
    finally:
        rpc.close()


def test_stdio_transport_handshake_responses_and_server_requests(tmp_path):
    executable = tmp_path / "fake-codex"
    executable.write_text(f"#!{sys.executable}\n" + '''import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"id": msg["id"], "result": {"userAgent": "test"}}), flush=True)
    elif msg.get("method") == "ping":
        print(json.dumps({"id": 99, "method": "approve", "params": {}}), flush=True)
        print(json.dumps({"id": msg["id"], "result": {"ok": True}}), flush=True)
''')
    executable.chmod(0o700)
    events = []
    rpc = AppServer(str(executable), events.append)
    try:
        assert rpc.request("ping", {}) == {"ok": True}
        assert events[0]["id"] == 99 and events[0]["method"] == "approve"
        assert rpc.version is None and not rpc.outdated()
    finally:
        rpc.close()


class SyntheticCodexProcess:
    """An in-memory app-server whose stdout can end while its process stays alive."""

    def __init__(self, stderr: bytes):
        self.output = queue.Queue()
        self.stdout = SimpleNamespace(readline=lambda limit: self.output.get() or "")
        self.stdin = SimpleNamespace(write=self.write, flush=lambda: None)
        self.stderr = io.TextIOWrapper(io.BytesIO(stderr))
        self.pid = 999
        self.returncode = None
        self.output_ended = False
        self.terminated = False
        self.reaped = False
        self.loaded = False
        self.calls = []
        self.replies = []

    def poll(self):
        return self.returncode

    def write(self, line):
        if self.output_ended:
            raise BrokenPipeError("stdout already ended")
        message = json.loads(line)
        if "method" not in message:
            self.replies.append(message)
            return
        method = message["method"]
        self.calls.append(method)
        if "id" not in message:
            return
        result = {}
        if method == "pending":
            self.end_output()
            return
        if method in {"thread/start", "thread/resume"}:
            self.loaded = True
            result = {"thread": {"id": SESSION_B}, "serviceTier": "default"}
        elif method == "turn/start":
            if not self.loaded:
                self.output.put(json.dumps({"id": message["id"], "error": {"message": "thread not loaded"}}))
                return
            result = {"turn": {"id": "turn1"}}
        self.output.put(json.dumps({"id": message["id"], "result": result}))

    def end_output(self):
        if not self.output_ended:
            self.output_ended = True
            self.output.put(None)

    def terminate(self):
        self.terminated = True
        self.returncode = 0
        self.end_output()

    def wait(self, timeout):
        assert self.returncode is not None
        self.reaped = True
        return self.returncode


def synthetic_transport(monkeypatch, on_event, stderrs: list[bytes]):
    processes = []

    def spawn(*args, **kwargs):
        if processes:
            assert processes[-1].terminated and processes[-1].reaped
        process = SyntheticCodexProcess(stderrs[len(processes)])
        processes.append(process)
        return process

    monkeypatch.setattr("cockpit.codex_agent.subprocess.Popen", spawn)
    monkeypatch.setattr("cockpit.codex_agent.installed_version", lambda command: None)
    return AppServer("/synthetic-codex", on_event), processes


@pytest.mark.parametrize("method", ["thread/resume", "thread/start"])
@pytest.mark.parametrize("reconnect", [False, True])
def test_thread_response_followed_by_eof_cannot_restore_loaded_state(world, agent, monkeypatch, method, reconnect):
    if method == "thread/resume":
        agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
        finish(agent)
        agent.rpc.close()
    agent.rpc, processes = synthetic_transport(monkeypatch, agent.event, [b"Error: first boom\n", b"Error: second boom\n"])
    request = agent.rpc._request

    def disconnect_after_response(request_method, params, *args):
        result = request(request_method, params, *args)
        if request_method == method and len(processes) == 1:
            processes[0].end_output()
            agent.rpc._reader.join(timeout=2)
            assert not agent.rpc._reader.is_alive()
            if reconnect:
                agent.rpc.start()
        return result

    monkeypatch.setattr(agent.rpc, "_request", disconnect_after_response)
    try:
        with pytest.raises(CodexError, match=re.escape("disconnected: Error: first boom; no prompt was sent")):
            if method == "thread/start":
                agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
            else:
                agent.send(SESSION_B, "continue")
        assert SESSION_B not in agent._loaded
        assert "turn/start" not in processes[0].calls
        agent.send(SESSION_B, "retry")
        assert processes[1].calls == ["initialize", "initialized", "thread/resume", "turn/start"]
        assert agent.lookup(SESSION_B).working_now
    finally:
        agent.rpc.close()


def test_a_slow_resume_still_delivers_the_message(world, agent, monkeypatch):
    # SPEC SESSION-35: Codex reads a long thread's whole record before it answers a resume, so a resume gets longer
    # than any other request.
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    finish(agent)
    agent.rpc.close()
    monkeypatch.setattr(codex_agent, "REQUEST_SECONDS", 1.0)
    monkeypatch.setattr(codex_agent, "RESUME_SECONDS", 30)
    write = SyntheticCodexProcess.write
    delayed = []

    def slow_resume(process, line):
        method = json.loads(line).get("method")
        if method == "thread/resume":
            delayed.append(threading.Thread(target=lambda: (time.sleep(1.6), write(process, line))))
            delayed[-1].start()
        elif method != "unanswered":
            write(process, line)

    monkeypatch.setattr(SyntheticCodexProcess, "write", slow_resume)
    agent.rpc, processes = synthetic_transport(monkeypatch, agent.event, [b""])
    try:
        agent.send(SESSION_B, "continue")
        assert processes[0].calls == ["initialize", "initialized", "thread/resume", "turn/start"]
        assert agent.lookup(SESSION_B).working_now
        asked = time.monotonic()
        with pytest.raises(CodexError, match="Delivery uncertain: Codex unanswered timed out"):
            agent.rpc.request("unanswered", {})
        assert time.monotonic() - asked < codex_agent.RESUME_SECONDS
    finally:
        for thread in delayed:
            thread.join()
        agent.rpc.close()


@pytest.mark.parametrize("load_method", ["start", "resume", "loaded"])
def test_turn_start_uses_the_connection_that_loaded_the_thread(world, agent, monkeypatch, load_method):
    if load_method != "start":
        agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
        finish(agent)
        agent.rpc.close()
    agent.rpc, processes = synthetic_transport(monkeypatch, agent.event, [b"", b""])
    if load_method == "loaded":
        agent.send(SESSION_B, "load")
        finish(agent)
    save = agent._save

    def reconnect_before_turn(session_id, **changes):
        save(session_id, **changes)
        if changes.get("state") == "working":
            agent.rpc.close()
            agent.rpc.start()

    monkeypatch.setattr(agent, "_save", reconnect_before_turn)
    try:
        with pytest.raises(CodexError):
            if load_method == "start":
                agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
            else:
                agent.send(SESSION_B, "continue")
        assert processes[1].calls == ["initialize", "initialized"]
        assert SESSION_B not in agent._loaded
        assert SESSION_B not in agent._active
        monkeypatch.setattr(agent, "_save", save)
        agent.send(SESSION_B, "retry")
        assert processes[1].calls[-2:] == ["thread/resume", "turn/start"]
    finally:
        agent.rpc.close()


def test_eof_with_a_live_process_fails_pending_requests_and_replaces_it(monkeypatch):
    events = []
    rpc, processes = synthetic_transport(monkeypatch, events.append, [b"", b""])
    try:
        rpc.start()
        with pytest.raises(CodexError, match="^Delivery uncertain: Codex app-server disconnected"):
            rpc.request("pending", {})
        rpc._reader.join(timeout=2)
        assert not rpc._reader.is_alive()
        assert rpc._waiting == {}
        assert events[-1]["method"] == "cockpit/disconnected"
        assert processes[0].poll() is None
        rpc.start()
        assert rpc.process is not processes[0]
        assert processes[0].terminated and processes[0].reaped
        assert rpc.request("ping", {}) == {}
    finally:
        rpc.close()


def test_a_message_cockpit_fails_to_handle_is_logged_and_the_app_server_keeps_running(agent, monkeypatch, caplog):
    agent.rpc, processes = synthetic_transport(monkeypatch, agent.event, [b""])
    save = agent._save

    def locked(session_id, **changes):
        if changes.get("state") == "done":
            raise sqlite3.OperationalError("database is locked")
        save(session_id, **changes)

    def record(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(agent, "_save", locked)
    monkeypatch.setattr(agent, "_record", record)
    try:
        agent.rpc.start()
        output = processes[0].output
        output.put("not json")
        output.put(json.dumps({"method": "turn/started", "params": {"threadId": SESSION_B, "turn": {"id": "turn1"}}}))
        output.put(json.dumps({"method": "turn/completed", "params": {"threadId": SESSION_B, "turn": {"status": "completed"}}}))
        output.put(json.dumps({"id": 7, "method": "item/commandExecution/requestApproval", "params": {"threadId": SESSION_B}}))
        output.put(json.dumps({"id": [1], "result": {}}))
        unread: queue.Queue = queue.Queue(maxsize=1)
        with agent.rpc._lock:
            agent.rpc._waiting[99] = unread
        output.put(json.dumps({"id": 99, "result": {"first": True}}))
        output.put(json.dumps({"id": 99, "result": {}}))
        assert agent.rpc.request("ping", {}) == {}
        assert unread.get_nowait() == {"id": 99, "result": {"first": True}}
        assert not processes[0].terminated
        assert SESSION_B not in agent._active and agent._pending == {}
        assert processes[0].replies == [{"id": 7, "error": {
            "code": -32603, "message": "Cockpit failed to handle item/commandExecution/requestApproval"}}]
        assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
            "Codex app-server sent a line that is not a JSON object (8 characters); skipped",
            "handling Codex's turn/completed failed; skipped",
            "handling Codex's item/commandExecution/requestApproval failed; skipped",
            "Codex app-server sent a reply without a usable id; skipped",
            "Codex app-server answered request 99 twice; skipped the second answer"]
    finally:
        agent.rpc.close()


def test_an_app_server_is_outdated_once_another_codex_is_installed(tmp_path):
    installed = tmp_path / "installed-version"
    installed.write_text("0.165.0")
    script = tmp_path / "codex"
    script.write_text(f"#!{sys.executable}\n" + f'''import json, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli " + pathlib.Path({str(installed)!r}).read_text())
    sys.exit(0)
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({{"id": msg["id"], "result": {{}}}}), flush=True)
''')
    script.chmod(0o700)
    rpc = AppServer(str(script), lambda event: None)
    try:
        assert not rpc.outdated()
        rpc.request("ping", {})
        assert rpc.version == "0.165.0" and not rpc.outdated()
        installed.unlink()  # midway through an install, Codex cannot run
        assert not rpc.outdated()
        installed.write_text("0.166.0")
        assert rpc.outdated()
    finally:
        rpc.close()
    assert not rpc.outdated()


def test_an_app_server_that_has_not_started_asks_codex_its_version_only_to_start(tmp_path, monkeypatch):
    asked = []

    def version(command):
        asked.append(command)
        return "0.165.0"

    monkeypatch.setattr(codex_agent, "installed_version", version)
    script = tmp_path / "codex"
    script.write_text(f"#!{sys.executable}\n" + '''import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
''')
    script.chmod(0o700)
    rpc = AppServer(str(script), lambda event: None)
    try:
        assert not rpc.outdated()
        assert asked == []
        rpc.request("ping", {})
        assert len(asked) == 1
    finally:
        rpc.close()


def test_a_codex_whose_version_hangs_or_is_a_prerelease_is_no_new_version(tmp_path, monkeypatch, caplog):
    script = tmp_path / "codex"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    script.chmod(0o700)
    monkeypatch.setattr("cockpit.codex_agent.VERSION_TIMEOUT_SECONDS", 0.2)
    assert codex_agent.installed_version(str(script)) is None
    assert "did not answer" in caplog.text
    script.write_text(f"#!{sys.executable}\nprint('codex-cli 0.172.0-alpha.1')\n")
    assert codex_agent.installed_version(str(script)) is None


def test_a_finished_tool_call_s_output_is_not_held_for_the_rest_of_the_turn(agent):
    agent.event({"method": "turn/started", "params": {"threadId": SESSION_B, "turn": {"id": "turn1"}}})
    command = {"id": "cmd1", "type": "commandExecution", "command": "make test"}
    agent.event({"method": "item/started", "params": {"threadId": SESSION_B, "item": command}})
    assert agent._items[SESSION_B]["cmd1"] == command
    agent.event({"method": "item/completed", "params": {"threadId": SESSION_B,
                 "item": command | {"aggregatedOutput": "x" * 100_000}}})
    assert "cmd1" not in agent._items[SESSION_B]
    agent.event({"method": "item/completed", "params": {"threadId": SESSION_B,
                 "item": {"id": "reply", "type": "agentMessage", "text": "Tests pass"}}})
    assert list(agent._items[SESSION_B]) == ["reply"]


class Timers:
    """threading.Timer that the test fires by hand."""

    def __init__(self):
        self.started = []

    def __call__(self, seconds, function, args):
        timers = self

        class Timer:
            daemon = False

            def start(self):
                timers.started.append((seconds, function, args))

        return Timer()

    def fire(self):
        for _, function, args in self.started:
            function(*args)


RETRY_429 = {"method": "error", "params": {"threadId": SESSION_B, "turnId": "turn1", "willRetry": True, "error": {
    "message": "Reconnecting... 1/5", "additionalDetails": "exceeded retry limit, last status: 429 Too Many Requests",
    "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 429}}}}}


def test_a_turn_stalled_in_a_retry_fails_and_frees_the_thread(world, agent, monkeypatch):
    # Out of 429 reconnects, Codex can announce one more retry and then send nothing for the turn.
    monkeypatch.setattr(codex_agent.threading, "Timer", timers := Timers())
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event(RETRY_429)
    session = agent.lookup(SESSION_B)
    assert session.working_now and session.detail.startswith("Reconnecting... 1/5")
    assert [seconds for seconds, _, _ in timers.started] == [codex_agent.RETRY_STALL_SECONDS]
    timers.fire()
    session = agent.lookup(SESSION_B)
    assert session.state == "failed" and not session.working_now
    assert "rate or usage limit (HTTP 429)" in session.detail and "Reconnecting... 1/5" in session.detail
    # The interrupt's turn/completed, which FakeRpc sends at once, leaves the turn failed.
    assert agent.rpc.calls[-1] == ("turn/interrupt", {"threadId": SESSION_B, "turnId": "turn1"})
    assert agent.lookup(SESSION_B).state == "failed"
    agent.send(SESSION_B, "try again")
    assert agent.lookup(SESSION_B).working_now


def test_output_after_a_retry_notice_keeps_the_turn(world, agent, monkeypatch):
    monkeypatch.setattr(codex_agent.threading, "Timer", timers := Timers())
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event(RETRY_429)
    agent.event({"method": "item/started", "params": {"threadId": SESSION_B, "item": {"id": "r1", "type": "reasoning"}}})
    timers.fire()
    assert agent.lookup(SESSION_B).working_now
    assert "turn/interrupt" not in [method for method, _ in agent.rpc.calls]
    finish(agent)
    assert agent.lookup(SESSION_B).state == "done"


def test_only_text_from_the_retrying_turn_clears_the_retry_timer(world, agent, monkeypatch):
    monkeypatch.setattr(codex_agent.threading, "Timer", timers := Timers())
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    for turn_id, text in [("old-turn", "old text"), ("turn1", "")]:
        agent.event(RETRY_429)
        agent.event({"method": "item/agentMessage/delta", "params": {"threadId": SESSION_B,
                     "turnId": turn_id, "delta": text}})
        assert SESSION_B in agent._retrying
    agent.event({"method": "item/agentMessage/delta", "params": {"threadId": SESSION_B,
                 "turnId": "turn1", "delta": "Working again"}})
    timers.fire()
    assert agent.lookup(SESSION_B).working_now
    assert "turn/interrupt" not in [method for method, _ in agent.rpc.calls]


def test_cockpit_routes_a_completion_without_a_thread_by_its_turn_id(world, agent, caplog):
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event({"method": "turn/started", "params": {"threadId": "second-thread", "turn": {"id": "second-turn"}}})
    agent.event({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
    assert "without a thread ID or a unique active turn ID" in caplog.text
    assert set(agent._active) == {SESSION_B, "second-thread"}
    agent.event({"method": "turn/completed", "params": {"turn": {"id": "turn1", "status": "completed"}}})
    assert agent.lookup(SESSION_B).state == "done"
    assert set(agent._active) == {"second-thread"}
    agent.event({"method": "turn/started", "params": {"threadId": SESSION_B, "turn": {"id": "next-turn"}}})
    agent.event({"method": "turn/completed", "params": {"threadId": SESSION_B,
                 "turn": {"id": "turn1", "status": "completed"}}})
    assert agent.lookup(SESSION_B).working_now


def test_a_stalled_turn_holds_the_thread_until_codex_ends_it(world, agent, monkeypatch):
    # Codex adds a message sent while its turn still runs to that turn, so the thread waits for the stalled turn's end.
    monkeypatch.setattr(codex_agent.threading, "Timer", timers := Timers())
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event(RETRY_429)
    request = agent.rpc.request

    def interrupt(method, params):
        if method != "turn/interrupt":
            return request(method, params)
        with pytest.raises(CodexError, match="still working"):
            agent.send(SESSION_B, "try again")
        agent.event({"method": "item/completed", "params": {"threadId": SESSION_B, "turnId": "turn1",
                     "item": {"id": "late", "type": "agentMessage", "text": "Half a reply"}}})
        agent.event({"method": "turn/completed", "params": {"threadId": SESSION_B,
                     "turn": {"id": "turn1", "status": "interrupted"}}})
        return {}

    monkeypatch.setattr(agent.rpc, "request", interrupt)
    timers.fire()
    session = agent.lookup(SESSION_B)
    assert session.state == "failed" and session.detail.startswith("Codex retried after a rate or usage limit")
    agent.send(SESSION_B, "try again")
    assert agent.lookup(SESSION_B).working_now


def test_a_stalled_turn_codex_never_ends_stays_busy_until_a_disconnect(world, agent, monkeypatch):
    monkeypatch.setattr(codex_agent.threading, "Timer", timers := Timers())
    agent.start(world.checkout, "test", "hello", "gpt-6.2-sol", "high", "standard")
    agent.event(RETRY_429)
    request = agent.rpc.request
    monkeypatch.setattr(agent.rpc, "request",
                        lambda method, params: {} if method == "turn/interrupt" else request(method, params))
    timers.fire()
    with pytest.raises(CodexError, match="still working"):
        agent.send(SESSION_B, "try again")
    agent.event({"method": "cockpit/disconnected", "params": {"reason": ""}})
    session = agent.lookup(SESSION_B)
    assert session.state == "failed" and session.detail.startswith("Codex retried after a rate or usage limit")


@pytest.mark.parametrize("ending", ["\n", ""])
def test_a_message_past_the_size_cap_fails_the_connection_like_a_disconnect(tmp_path, monkeypatch, caplog, ending):
    monkeypatch.setattr("cockpit.codex_agent.MESSAGE_MAX", 100)
    executable = tmp_path / "fake-codex"
    executable.write_text(f"#!{sys.executable}\n" + f'''import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({{"id": msg["id"], "result": {{}}}}), flush=True)
    elif msg.get("method") == "ping":
        print(json.dumps({{"method": "near", "params": {{"text": "x" * 40}}}}), flush=True)
        print("WARN unrelated", file=sys.stderr, flush=True)
        sys.stdout.write(json.dumps({{"id": msg["id"], "result": {{"text": "x" * 101}}}}) + {ending!r})
        sys.stdout.flush()
''')
    executable.chmod(0o700)
    events = []
    rpc = AppServer(str(executable), events.append)
    try:
        with pytest.raises(CodexError, match="disconnected: Codex app-server sent a message over 100 characters"):
            rpc.request("ping", {})
        rpc._reader.join(timeout=5)
        assert [event["method"] for event in events] == ["near", "cockpit/disconnected"]
        assert events[1]["params"]["reason"] == ": Codex app-server sent a message over 100 characters"
        assert "over 100 characters" in caplog.text
    finally:
        rpc.close()
