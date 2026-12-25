"""The model picker (SPEC SESSION-22): each model's own efforts, the user's past picks that rank its suggestions, and
the starred models with their default, saved so the newest change wins."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from cockpit import config, db, store
from tests.conftest import World

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)


@pytest.fixture
def all_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, providers=("claude", "codex", "gemini")))


def test_each_model_offers_its_own_efforts(world: World, all_agents: None) -> None:
    conn = db.connect(world.db_path)
    try:
        assert store.start_options(conn, "codex", {"model": "gpt-6.3-astra", "effort": "persistent"})[1]["effort"] == "persistent"
        with pytest.raises(store.Invalid, match="codex model gpt-6-luna offers no effort ultra"):
            store.start_options(conn, "codex", {"model": "gpt-6-luna", "effort": "ultra"})
        # The default Codex model, gpt-6.3-astra, takes ultra.
        assert store.start_options(conn, "codex", {"effort": "ultra"})[1]["effort"] == "ultra"
        chosen = {"model": "gpt-6-luna", "effort": "persistent", "account": None, "speed": None}
        assert store.still_offered(conn, "codex", chosen) == (
            "codex", chosen | {"effort": None}, ["effort persistent"])
    finally:
        conn.close()


def _pick(conn, author: str, provider: str | None, model: str | None, at: datetime, via: str = "new") -> None:
    options = f'{{"model": "{model}"}}' if model else None
    conn.execute(
        "INSERT INTO messages (author, session_id, text, state, via, created_at, provider, new_options)"
        " VALUES (?, 'session-1', 'go', 'sent', ?, ?, ?, ?)",
        (author, via, at.strftime("%Y-%m-%dT%H:%M:%SZ"), provider, options),
    )


def test_picks_count_less_with_age_and_only_the_user_s(world: World, all_agents: None) -> None:
    conn = db.connect(world.db_path)
    try:
        _pick(conn, "user", "codex", "gpt-6.2-sol", NOW)
        _pick(conn, "user", "codex", "gpt-6.2-sol", NOW - timedelta(days=5))
        # A new session left at the defaults counts for the default provider's default model.
        _pick(conn, "user", None, None, NOW - timedelta(days=10))
        # A reply that moved its session to another model counts too.
        _pick(conn, "user", "claude", "claude-sonnet-5-6", NOW, via="resume")
        _pick(conn, "agent:sweep", "codex", "gpt-6-luna", NOW)
        _pick(conn, "user", "codex", "gpt-6-luna", NOW - timedelta(days=61))
        scores = store.model_pick_scores(conn, NOW)
    finally:
        conn.close()
    default = config.SESSION_OPTIONS[config.setup().default_provider]["models"][0][0]
    assert scores == pytest.approx({
        "codex/gpt-6.2-sol": 1.5,
        f"{config.setup().default_provider}/{default}": 0.25,
        "claude/claude-sonnet-5-6": 1.0,
    })


def test_stars_save_and_an_older_change_never_overwrites_a_newer(world: World, all_agents: None) -> None:
    put = lambda body: world.client.put("/api/model-picker", json=body, headers=world.user())  # noqa: E731
    stars = {"favorites": ["codex/gpt-6.3-astra", "claude/claude-opus-5-5"], "default": "codex/gpt-6.3-astra", "at": 2000}
    saved = put(stars)
    assert saved.status_code == 200, saved.text
    assert saved.json() == stars
    # A change the page made earlier arrives late and is answered with the newer one it lost to.
    assert put({"favorites": [], "default": None, "at": 1000}).json() == stars
    state = world.client.get("/api/state").json()
    assert state["model_picker"] == stars
    opus = state["session_options"]["claude"]["models"][0]
    assert (opus["name"], opus["efforts"], opus["released"]) == (
        "claude-opus-5-6", config.SESSION_OPTIONS["claude"]["efforts"], "2026-12-21")


@pytest.mark.parametrize(("body", "error"), [
    ({"favorites": ["codex/gpt-9"], "default": None, "at": 1}, "no model codex/gpt-9 to star"),
    ({"favorites": ["grok/default"], "default": None, "at": 1}, "no model grok/default to star"),
    ({"favorites": ["claude/claude-opus-5-5"] * 2, "default": None, "at": 1}, "a model is starred twice"),
    ({"favorites": [], "default": "claude/claude-opus-5-5", "at": 1}, "the default model must be starred"),
])
def test_stars_must_name_offered_models(world: World, all_agents: None, body: dict, error: str) -> None:
    refused = world.client.put("/api/model-picker", json=body, headers=world.user())
    assert refused.status_code == 400
    assert error in refused.text


def test_a_star_on_a_model_no_longer_offered_stays_until_taken_off(world: World, all_agents: None) -> None:
    conn = db.connect(world.db_path)
    try:
        db.kv_set(conn, store.MODEL_PICKER_KEY, {"favorites": ["codex/gpt-5-retired"], "default": None, "at": 1})
        kept = ["codex/gpt-5-retired", "claude/claude-opus-5-5"]
        assert store.set_model_picker(conn, kept, None, 2)["favorites"] == kept
        assert store.set_model_picker(conn, ["claude/claude-opus-5-5"], None, 3)["favorites"] == ["claude/claude-opus-5-5"]
        with pytest.raises(store.Invalid, match="no model codex/gpt-5-retired to star"):
            store.set_model_picker(conn, kept, None, 4)
    finally:
        conn.close()
