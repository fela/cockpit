from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cockpit import config, db, hub

NOW = datetime.now(UTC).replace(microsecond=0)

# Each test runs with a [hub] table in the setup whose key file is missing, until it supplies a stand-in hub.
pytestmark = pytest.mark.usefixtures("hub_on")


def reading(used):
    return {"used_percentage": used, "resets_at": (NOW + timedelta(days=1)).timestamp(), "captured_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_hub_capacity_uses_saved_per_model_limits_and_every_route_without_requests(world, tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("test-key")
    reader = hub.Hub("http://unused", key, {}, (), {}, world.db_path, lambda accounts, now: None)
    reader._listed = ([{"id": "a", "provider": "claude"}, {"id": "b", "provider": "codex"}], NOW.isoformat())
    hub.register_availability_reader(world.db_path, reader)
    monkeypatch.setattr(reader, "_send", lambda *args: (_ for _ in ()).throw(AssertionError("quota request")))
    conn = db.connect(world.db_path)
    db.kv_set(conn, hub.LIMITS_KEY, {
        "claude/a": {"windows": {"seven_day": reading(70)}, "models": {"Fable": reading(100)}},
        "codex/b": {"windows": {"seven_day": reading(95)}, "models": {}},
    })
    capacity = hub.model_capacity(conn, NOW)
    assert capacity[config.MAIN_MODEL]["state"] == "available"
    assert datetime.fromisoformat(capacity[config.MAIN_MODEL]["observed_at"]) == NOW
    assert capacity["claude-fable-5-2"]["state"] == "limited"
    assert capacity["gpt-6.2-sol"]["state"] == "low"
    reader._listed[0].append({"id": "c", "provider": "claude"})
    assert hub.model_capacity(conn, NOW)["claude-fable-5-2"]["state"] == "unknown"
    reader._listed = (reader._listed[0], (NOW - timedelta(minutes=10)).isoformat())
    assert hub.model_capacity(conn, NOW) == {}
    conn.close()


@pytest.mark.parametrize("unavailable", [False, True])
def test_a_held_model_keeps_its_own_reset_time(world, tmp_path, unavailable):
    key = tmp_path / "key"
    key.write_text("test-key")
    reader = hub.Hub("http://unused", key, {}, (), {}, world.db_path, lambda accounts, now: None)
    until = (NOW + timedelta(minutes=10)).isoformat()
    account_until = (NOW + timedelta(minutes=2)).isoformat()
    longer_account_hold = (NOW + timedelta(minutes=5)).isoformat()
    cooldowns = [{"scope": "model", "model_key": "gpt-6.2-astra", "http_status": 429, "retry_at": until}]
    if unavailable:
        cooldowns.append({"scope": "credential", "retry_at": longer_account_hold})
    reader._listed = ([{"id": "b", "provider": "codex", "quota_blocked": True, "unavailable": unavailable,
                        "next_retry_after": account_until if unavailable else None,
                        "cooldowns": cooldowns}], NOW.isoformat())
    hub.register_availability_reader(world.db_path, reader)
    conn = db.connect(world.db_path)
    db.kv_set(conn, hub.LIMITS_KEY, {"codex/b": {"windows": {"seven_day": reading(2)}, "models": {}}})
    capacity = hub.model_capacity(conn, NOW)
    assert capacity["gpt-6.2-astra"]["state"] == "limited"
    assert capacity["gpt-6.2-astra"]["resets_at"] == until
    assert capacity["gpt-6.2-sol"]["state"] == ("limited" if unavailable else "available")
    if unavailable:
        assert capacity["gpt-6.2-sol"]["resets_at"] == longer_account_hold
    conn.close()


@pytest.mark.parametrize("unavailable", [False, True])
def test_fable_weekly_reset_outlasts_the_hubs_model_cooldown(world, tmp_path, unavailable):
    key = tmp_path / "key"
    key.write_text("test-key")
    reader = hub.Hub("http://unused", key, {}, (), {}, world.db_path, lambda accounts, now: None)
    model = "claude-fable-5-2"
    until = (NOW + timedelta(minutes=2)).isoformat()
    reader._listed = ([{"id": "a", "provider": "claude", "quota_blocked": True, "unavailable": unavailable,
                        "next_retry_after": until if unavailable else None, "cooldowns": [
                            {"scope": "model", "model_key": model, "http_status": 429, "retry_at": until},
                        ]}], NOW.isoformat())
    hub.register_availability_reader(world.db_path, reader)
    conn = db.connect(world.db_path)
    db.kv_set(conn, hub.LIMITS_KEY, {
        "claude/a": {"windows": {"seven_day": reading(66)}, "models": {"Fable": reading(100)}},
    })
    capacity = hub.model_capacity(conn, NOW)
    assert capacity[model]["state"] == "limited"
    assert capacity[model]["resets_at"] == (NOW + timedelta(days=1)).isoformat()
    assert capacity[config.MAIN_MODEL]["state"] == ("limited" if unavailable else "available")
    conn.close()

