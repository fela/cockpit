"""The phone widget's feed (SPEC API-10): a secret link on the public host that answers the top of the queue as JSON."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from cockpit import auth, config, db
from cockpit.app import create_app
from cockpit.views import read as read_view
from tests.conftest import COOKIE_KEY, EMAIL, ORIGIN, PUBLIC_ORIGIN, World
from tests.test_api import agent_client, put_card, run_sql
from tests.test_settings import setup_with_settings


def make_link(world: World, monkeypatch) -> str:
    monkeypatch.setattr(config, "setup", setup_with_settings)
    made = world.client.post("/api/widget-link", headers=world.user())
    assert made.status_code == 200, made.text
    return made.json()["url"]


def test_the_feed_answers_the_queue_with_titles_asks_and_links(world: World, visitor: TestClient, monkeypatch) -> None:
    first = put_card(world, "decide:export", ask="Keep the export?", score=80, body="Private body text")
    put_card(world, "check:copy", ask="Check the new copy", score=60)
    url = make_link(world, monkeypatch)
    assert url.startswith(f"{PUBLIC_ORIGIN}/p/")

    served = visitor.get(url.removeprefix(PUBLIC_ORIGIN))
    assert served.status_code == 200, served.text
    assert served.headers["cache-control"] == "no-store"
    assert served.headers["access-control-allow-origin"] == "*"
    feed = served.json()
    assert feed["waiting_on_you"] == 2 and feed["cockpit"] == ORIGIN
    assert feed["queue"][0] == {
        "task": "decide:export", "ask": "Keep the export?", "link": f"{ORIGIN}/#item/{first['step']['item_id']}",
    }
    assert [entry["ask"] for entry in feed["queue"]] == ["Keep the export?", "Check the new copy"]
    assert isinstance(feed["oldest_waiting_minutes"], int) and feed["top_cards"] == []
    assert "Private body text" not in served.text


def test_a_queue_over_its_four_places_counts_every_step_and_lists_four(world: World, visitor: TestClient,
                                                                       monkeypatch) -> None:
    for number in range(6):
        put_card(world, f"check:{number}", ask=f"Check {number}", score=60 - number)
    # Woken snoozes and reopened steps can hold the queue over its four places for a while.
    run_sql(world, "UPDATE steps SET queued_at = '2026-01-05T08:00:00Z'")
    run_sql(world, "UPDATE steps SET queued_at = '2026-01-04T08:00:00Z' WHERE need = 'check:5'")
    feed = visitor.get(make_link(world, monkeypatch).removeprefix(PUBLIC_ORIGIN)).json()
    assert feed["waiting_on_you"] == 6 and [entry["ask"] for entry in feed["queue"]] == [f"Check {n}" for n in range(4)]
    # The oldest wait is the sixth step's, past the four the feed lists.
    since = (datetime.now(UTC) - datetime(2026, 1, 4, 8, tzinfo=UTC)).total_seconds() // 60
    assert since - 1 <= feed["oldest_waiting_minutes"] <= since


def test_an_empty_queue_answers_an_empty_feed(world: World, visitor: TestClient, monkeypatch) -> None:
    feed = visitor.get(make_link(world, monkeypatch).removeprefix(PUBLIC_ORIGIN)).json()
    assert (feed["waiting_on_you"], feed["oldest_waiting_minutes"], feed["queue"]) == (0, None, [])


def test_the_link_stays_until_turned_off_and_then_is_gone_for_good(world: World, visitor: TestClient,
                                                                    monkeypatch) -> None:
    url = make_link(world, monkeypatch)
    assert make_link(world, monkeypatch) == url
    assert world.client.get("/api/settings", headers=world.user()).json()["widget"] is True

    # A session may stop the feed; stopping is the safe direction.
    assert agent_client(world).delete("/api/widget-link", headers=world.agent()).json() == {"widget": False}
    assert visitor.get(url.removeprefix(PUBLIC_ORIGIN)).status_code == 404
    assert world.client.get("/api/settings", headers=world.user()).json()["widget"] is False
    assert make_link(world, monkeypatch) != url


def test_settings_says_whether_a_link_can_be_made(world: World, monkeypatch) -> None:
    monkeypatch.setattr(config, "setup", setup_with_settings)
    assert world.client.get("/api/settings", headers=world.user()).json()["sharing"] is True
    app = create_app(replace(world.settings, public_origin=""), world.deliverer, world.cache, world.spend_index,
                     world.codex_index, [], read_view)
    browser = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    browser.cookies.set(auth.SESSION_COOKIE, auth.session_cookie_value(COOKIE_KEY, EMAIL, int(time.time()) + 3600))
    assert browser.get("/api/settings", headers=world.user()).json()["sharing"] is False
    refused = browser.post("/api/widget-link", headers=world.user())
    assert refused.status_code == 409 and "public_origin" in refused.json()["detail"]


def test_only_the_user_makes_the_link(world: World, monkeypatch) -> None:
    monkeypatch.setattr(config, "setup", setup_with_settings)
    refused = agent_client(world).post("/api/widget-link", headers=world.agent())
    assert refused.status_code == 403


def test_the_feed_answers_only_on_the_public_host(world: World, monkeypatch) -> None:
    path = make_link(world, monkeypatch).removeprefix(PUBLIC_ORIGIN)
    assert world.client.get(path, headers=world.user()).status_code == 404
    assert world.client.get(f"/p/{'x' * 43}", headers=world.user()).status_code == 404


def test_a_wrong_token_is_gone(world: World, visitor: TestClient, monkeypatch) -> None:
    make_link(world, monkeypatch)
    assert visitor.get(f"/p/{'x' * 43}").status_code == 404


def test_the_link_stays_out_of_the_action_history(world: World, monkeypatch) -> None:
    monkeypatch.setattr(config, "setup", setup_with_settings)
    made = world.client.post("/api/widget-link", headers=world.user() | {"x-cockpit-action": "action-widget-0001"})
    assert made.status_code == 200, made.text
    conn = db.connect(world.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM page_actions").fetchone()[0] == 0
    finally:
        conn.close()
