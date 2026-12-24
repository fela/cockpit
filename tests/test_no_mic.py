"""No mic (SPEC VIEW-38): the user skips, for a while, every step that needs a microphone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from cockpit import db
from tests.conftest import World
from tests.test_api import iso, put_card, queue_ids


def no_mic(world: World, until: str | None, status: int = 200, **fields) -> dict:
    response = world.client.post("/api/no-mic", json={"until": until} | fields, headers=world.user())
    assert response.status_code == status, response.text
    return response.json()


def ahead(**fields) -> str:
    return iso(datetime.now(UTC) + timedelta(**fields))


def step_of(world: World, step_id: int) -> dict:
    state = world.client.get("/api/state").json()
    return next(step for group in ("queue", "ready_next", "snoozed") for step in state[group] if step["id"] == step_id)


def test_no_mic_holds_the_marked_steps_and_ending_it_brings_them_back(world: World) -> None:
    video = put_card(world, "video", needs_mic=True)["step"]["id"]
    plain = put_card(world, "plain")["step"]["id"]
    assert step_of(world, video)["needs_mic"] in (True, 1)
    until = ahead(hours=3)
    assert no_mic(world, until)["no_mic"]["until"] == until
    assert queue_ids(world) == ([plain], [])
    held = step_of(world, video)
    assert held["snoozed_until"] == until and held["snooze_reason"] == "no mic"
    # One that comes meanwhile waits with them, and so does one an agent marks meanwhile.
    late = put_card(world, "late", needs_mic=True)["step"]["id"]
    put_card(world, "plain", needs_mic=True)
    assert queue_ids(world) == ([], [])
    assert step_of(world, late)["snoozed_until"] == step_of(world, plain)["snoozed_until"] == until
    assert no_mic(world, None) == {"no_mic": None}
    assert sorted(queue_ids(world)[0]) == [video, plain, late]
    assert step_of(world, video)["snooze_reason"] is None and step_of(world, video)["snoozed_until"] is None


def test_no_mic_on_an_unmarked_step_marks_it_and_undo_takes_the_mark_off(world: World) -> None:
    step_id = put_card(world, "video")["step"]["id"]
    no_mic(world, ahead(hours=1), step_id=step_id)
    assert step_of(world, step_id)["needs_mic"] and queue_ids(world) == ([], [])
    no_mic(world, None, step_id=step_id, needs_mic=False)
    assert not step_of(world, step_id)["needs_mic"] and queue_ids(world) == ([step_id], [])


def test_a_longer_snooze_of_the_users_own_stays_and_a_shorter_one_comes_back(world: World) -> None:
    long, short = (put_card(world, need, needs_mic=True)["step"]["id"] for need in ("long", "short"))
    soon, week = ahead(minutes=30), ahead(days=7)
    for step_id, until in ((short, soon), (long, week)):
        world.client.post(f"/api/steps/{step_id}/snooze", json={"until": until}, headers=world.user())
    until = ahead(hours=3)
    no_mic(world, until)
    assert step_of(world, long)["snoozed_until"] == week and step_of(world, long)["snooze_reason"] is None
    assert step_of(world, short)["snoozed_until"] == until
    # Pressing it again for another time moves the hold and still remembers the user's own snooze.
    later = ahead(hours=5)
    no_mic(world, later)
    assert step_of(world, short)["snoozed_until"] == later
    no_mic(world, None)
    assert step_of(world, short)["snoozed_until"] == soon and step_of(world, short)["snooze_reason"] is None
    assert step_of(world, long)["snoozed_until"] == week


def test_a_step_snoozed_for_less_that_gets_its_mark_during_the_hold_rests_until_the_hold_ends(world: World) -> None:
    short, long = (put_card(world, need)["step"]["id"] for need in ("short", "long"))
    soon, week = ahead(minutes=30), ahead(days=7)
    for step_id, until in ((short, soon), (long, week)):
        world.client.post(f"/api/steps/{step_id}/snooze", json={"until": until}, headers=world.user())
    until = ahead(hours=3)
    no_mic(world, until)
    for need in ("short", "long"):
        put_card(world, need, needs_mic=True)
    assert step_of(world, short)["snoozed_until"] == until and step_of(world, short)["snooze_reason"] == "no mic"
    assert step_of(world, long)["snoozed_until"] == week and step_of(world, long)["snooze_reason"] is None
    no_mic(world, None)
    assert step_of(world, short)["snoozed_until"] == soon and step_of(world, short)["snooze_reason"] is None
    assert step_of(world, long)["snoozed_until"] == week


def test_a_snooze_the_user_ended_stays_ended_when_the_step_is_held_again(world: World) -> None:
    step_id = put_card(world, "video", needs_mic=True)["step"]["id"]
    world.client.post(f"/api/steps/{step_id}/snooze", json={"until": ahead(minutes=30)}, headers=world.user())
    no_mic(world, ahead(hours=3))
    world.client.post(f"/api/steps/{step_id}/snooze", json={"until": None}, headers=world.user())
    for mark in (False, True):
        put_card(world, "video", needs_mic=mark)
    assert step_of(world, step_id)["snooze_reason"] == "no mic"
    no_mic(world, None)
    assert step_of(world, step_id)["snoozed_until"] is None


def test_one_held_step_wakes_alone_and_stays_awake(world: World) -> None:
    first, second = (put_card(world, need, needs_mic=True)["step"]["id"] for need in ("first", "second"))
    no_mic(world, ahead(hours=3))
    world.client.post(f"/api/steps/{first}/snooze", json={"until": None}, headers=world.user())
    assert queue_ids(world) == ([first], []) and step_of(world, second)["snooze_reason"] == "no mic"
    put_card(world, "first", needs_mic=True, ask="Reworded")
    assert queue_ids(world) == ([first], [])


def test_only_the_user_says_no_mic_and_for_a_time_to_come(world: World) -> None:
    assert world.client.post("/api/no-mic", json={"until": ahead(hours=1)}, headers=world.agent()).status_code == 403
    no_mic(world, ahead(hours=-1), 400)
    no_mic(world, ahead(hours=1), 404, step_id=999)
    assert world.client.get("/api/state", headers=world.user()).json()["no_mic"] is None


def test_a_no_mic_hold_counts_as_no_mic_and_not_as_putting_off(world: World) -> None:
    step_id = put_card(world, "video", needs_mic=True)["step"]["id"]
    no_mic(world, ahead(hours=3))
    held = step_of(world, step_id)
    assert held["snooze_reason"] == "no mic" and held["effort"]["snoozes"] == 0
    no_mic(world, None)
    assert step_of(world, step_id)["effort"]["snoozes"] == 0
    video = next(row for row in world.client.get("/api/patterns?days=1").json()["by_kind"] if row["name"] == "video")
    assert (video["no mic"], video["snoozed"]) == (1, 0)


def test_ending_no_mic_leaves_the_users_own_snooze_counted(world: World) -> None:
    step_id = put_card(world, "video", needs_mic=True)["step"]["id"]
    world.client.post(f"/api/steps/{step_id}/snooze", json={"until": ahead(minutes=30)}, headers=world.user())
    no_mic(world, ahead(hours=3))
    no_mic(world, None)
    assert step_of(world, step_id)["effort"]["snoozes"] == 1


def test_a_step_held_as_it_arrives_is_not_the_users_activity(world: World) -> None:
    no_mic(world, ahead(hours=3))
    step_id = put_card(world, "video", needs_mic=True)["step"]["id"]
    conn = db.connect(world.db_path)
    try:
        actors = [row[0] for row in conn.execute(
            "SELECT actor FROM events WHERE step_id = ? AND kind = 'step.no_mic'", (step_id,))]
        assert actors == ["cockpit"]
        assert conn.execute("SELECT COUNT(*) FROM events WHERE step_id = ? AND actor = 'user'", (step_id,)).fetchone()[0] == 0
    finally:
        conn.close()
