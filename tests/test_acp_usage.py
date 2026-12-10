"""Gemini's and Grok's use per session for the Usage page (SPEC SESSION-38), and Grok Build's sign-in step (SESSION-30),
against the stand-in agent (fake_acp.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cockpit import acp_usage, db
from cockpit.acp_agent import AcpAgent, AcpError
from tests.conftest import World
from tests.test_acp_agent import idle, put_agents_on_path, received, start, wait_until


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "cockpit.db"
    conn = db.connect(path)
    db.migrate(conn)
    conn.close()
    return path


@pytest.fixture
def agents(db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_ACP_ARGS", str(tmp_path / "args.jsonl"))
    put_agents_on_path(tmp_path / "bin", monkeypatch)
    made: list[AcpAgent] = []

    def make(provider: str) -> AcpAgent:
        made.append(AcpAgent(db_path, provider))
        return made[-1]

    yield make
    for agent in made:
        for connection in agent._connections.values():
            connection.close()


def used(db_path: Path) -> list[dict]:
    conn = db.connect(db_path)
    try:
        return [dict(row) for row in conn.execute(
            "SELECT session_id, provider, model, fresh, cached, output, reasoning FROM acp_usage ORDER BY id")]
    finally:
        conn.close()


def test_the_tokens_come_from_either_agents_answer() -> None:
    antigravity = {"stopReason": "end_turn", "usage": {"inputTokens": 9820, "outputTokens": 22, "cachedReadTokens": 800,
                                                       "cachedWriteTokens": 0, "thoughtTokens": 20, "totalTokens": 9842}}
    assert acp_usage.tokens_of(antigravity) == ({"fresh": 9020, "cached": 800, "output": 22, "reasoning": 20}, None)
    grok = {"stopReason": "end_turn", "_meta": {"modelId": "grok-4.7", "usage": {
        "inputTokens": 29769, "outputTokens": 24, "cachedReadTokens": 2176, "cacheCreationTokens": 0, "reasoningTokens": 23}}}
    assert acp_usage.tokens_of(grok) == ({"fresh": 27593, "cached": 2176, "output": 24, "reasoning": 23}, "grok-4.7")
    # No use, or counts that are no counts, are no row.
    assert acp_usage.tokens_of({"stopReason": "end_turn"}) is None
    assert acp_usage.tokens_of({"usage": {"inputTokens": 0, "outputTokens": 0}}) is None
    assert acp_usage.tokens_of({"usage": {"inputTokens": "12", "outputTokens": True, "cachedReadTokens": -5}}) is None
    # A cache read above the input it should be part of leaves no negative fresh input.
    assert acp_usage.tokens_of({"usage": {"inputTokens": 10, "cachedReadTokens": 50}})[0]["fresh"] == 0


def test_a_gemini_turn_keeps_its_tokens_on_the_sessions_model(agents, tmp_path: Path, db_path: Path) -> None:
    gemini = agents("gemini")
    sid = start(gemini, tmp_path, "Say hello [[USAGE]]", "default")
    wait_until(lambda: idle(gemini, sid))
    # Left on "default", the turn counts on the model Antigravity's session/new answer said it chose.
    assert used(db_path) == [{"session_id": sid, "provider": "gemini", "model": "gemini-3-flash",
                              "fresh": 200, "cached": 1000, "output": 30, "reasoning": 12}]
    # A turn whose answer reports no use adds nothing.
    gemini.send(sid, "Say hello again", restart=False)
    wait_until(lambda: idle(gemini, sid))
    assert len(used(db_path)) == 1


def test_a_gemini_turn_on_a_chosen_model_counts_on_that_model(agents, tmp_path: Path, db_path: Path) -> None:
    gemini = agents("gemini")
    sid = start(gemini, tmp_path, "Say hello [[USAGE]]", "gemini-4-neon")
    wait_until(lambda: idle(gemini, sid))
    assert [row["model"] for row in used(db_path)] == ["gemini-4-neon"]


def test_grok_signs_in_before_its_session_and_keeps_its_tokens(agents, tmp_path: Path, db_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ACP_GROK_SIGN_IN", "1")
    grok = agents("grok")
    sid = start(grok, tmp_path, "Say hello [[GROK USAGE]]", "default")
    wait_until(lambda: idle(grok, sid))
    assert grok.lookup(sid).state == "done"
    methods = [each.get("method") for each in received(tmp_path)[1:]]
    assert methods.index("authenticate") < methods.index("session/new")
    assert next(each for each in received(tmp_path) if each.get("method") == "authenticate")["params"] == {"methodId": "grok.com"}
    # Grok names the model it ran on, which counts over the session's "default".
    assert used(db_path) == [{"session_id": sid, "provider": "grok", "model": "grok-4.7",
                              "fresh": 1000, "cached": 2000, "output": 40, "reasoning": 25}]


def test_a_grok_that_offers_no_sign_in_method_is_not_asked_for_one(agents, tmp_path: Path) -> None:
    grok = agents("grok")
    sid = start(grok, tmp_path, "Say hello", "default")
    wait_until(lambda: idle(grok, sid))
    assert "authenticate" not in [each.get("method") for each in received(tmp_path)[1:]]


def test_antigravity_is_never_asked_to_sign_in(agents, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Even offered Grok's method, Antigravity keeps the sign-in its own CLI stored and gets no authenticate.
    monkeypatch.setenv("FAKE_ACP_GROK_SIGN_IN", "1")
    gemini = agents("gemini")
    with pytest.raises(AcpError, match="not signed in"):
        start(gemini, tmp_path, "Say hello", "default")
    assert "authenticate" not in [each.get("method") for each in received(tmp_path)[1:]]


def add_use(db_path: Path, session_id: str, provider: str, at: datetime, output: int, name: str = "a session") -> None:
    conn = db.connect(db_path)
    try:
        conn.execute("INSERT OR IGNORE INTO acp_sessions (session_id, provider, name, cwd, model, updated_at)"
                     " VALUES (?, ?, ?, '/work/app', 'default', ?)", (session_id, provider, name, db.now_iso()))
        acp_usage.record(conn, session_id, provider, "default", at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         {"fresh": 10, "cached": 90, "output": output, "reasoning": 1})
    finally:
        conn.close()


def test_the_summary_counts_each_agents_sessions_in_the_period(db_path: Path) -> None:
    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    add_use(db_path, "small", "gemini", now - timedelta(hours=2), 5)
    add_use(db_path, "big", "gemini", now - timedelta(hours=1), 500)
    add_use(db_path, "big", "gemini", now - timedelta(minutes=5), 500)
    add_use(db_path, "old", "gemini", now - timedelta(days=9), 9000)
    conn = db.connect(db_path)
    try:
        [gemini, grok] = acp_usage.summary(conn, now - timedelta(days=1), ("claude", "gemini", "grok"))
        # Grok is enabled but has no use: it still shows, empty. A provider with use the setup no longer enables shows too.
        only_use = acp_usage.summary(conn, now - timedelta(days=1), ("claude",))
    finally:
        conn.close()
    assert (gemini["name"], gemini["turns"]) == ("Gemini", 3)
    assert gemini["total"] == {"fresh": 30, "cached": 270, "output": 1005, "reasoning": 3}
    assert [row["session_id"] for row in gemini["sessions"]] == ["big", "small"]  # most tokens first; "old" is before the period
    assert gemini["sessions"][0] | {"tokens": None} == {
        "session_id": "big", "title": "a session", "cwd": "/work/app", "models": ["default"], "turns": 2,
        "first": "2026-12-02T11:00:00Z", "last": "2026-12-02T11:55:00Z", "tokens": None}
    assert (grok["name"], grok["turns"], grok["sessions"]) == ("Grok", 0, [])
    assert [agent["provider"] for agent in only_use] == ["gemini"]


def test_the_usage_report_lists_gemini_and_grok(world: World) -> None:
    add_use(world.db_path, "gem-1", "gemini", datetime.now(UTC) - timedelta(hours=1), 50, name="Fix the parser")
    body = world.client.get("/api/spend", params={"period": "7"}).json()
    [gemini] = body["agents"]  # the test setup enables neither agent; Gemini shows for its use
    assert gemini["provider"] == "gemini" and gemini["total"]["output"] == 50
    assert gemini["sessions"][0]["name"] == "Fix the parser"
