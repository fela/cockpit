"""SPEC NEXT-16: keep an opened or partially answered step at the top of the queue
while newer, stronger steps arrive, even with no timer running."""

from __future__ import annotations

from cockpit import db
from tests.conftest import World
from tests.test_api import agent_client, put_card, queue_ids
from tests.test_queue_order import returned


def hold(world: World, step_id: int) -> dict:
    held = world.client.post(f"/api/steps/{step_id}/hold", headers=world.user())
    assert held.status_code == 200, held.text
    return held.json()


def test_a_step_the_user_opened_keeps_its_place_when_stronger_work_arrives(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)["step"] for n in range(4)]
    assert hold(world, steps[3]["id"]) == {"held": True}
    pressing = [put_card(world, f"reply:{n}", ask=f"Ask {n}", score=95)["step"] for n in range(4)]
    queue, ready = queue_ids(world)
    assert steps[3]["id"] in queue
    assert sorted(queue) == sorted([steps[3]["id"], *(step["id"] for step in pressing[:3])])
    assert pressing[3]["id"] in ready


def test_only_the_step_the_user_opened_last_keeps_its_place(world: World) -> None:
    # The steps opened before it give way, so the queue shows the order the user gets their steps in.
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=20 + n)["step"] for n in range(4)]
    for step in steps:
        hold(world, step["id"])  # steps[3] last
    strong = put_card(world, "strong", ask="Strong step", score=95)["step"]
    queue, ready = queue_ids(world)
    assert strong["id"] in queue and steps[3]["id"] in queue and ready == [steps[0]["id"]]


def test_a_hold_needs_a_place_and_the_user(world: World) -> None:
    for n in range(4):
        put_card(world, f"n{n}", ask=f"Step {n}", score=70)
    waiting = put_card(world, "weak", ask="Weak step", score=10)["step"]
    assert hold(world, waiting["id"]) == {"held": False}
    refused = agent_client(world).post(f"/api/steps/{waiting['id']}/hold", headers=world.agent())
    assert refused.status_code == 403


def test_a_step_opened_before_its_hand_off_gives_way_once_returned(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)["step"] for n in range(4)]
    for step in steps:
        hold(world, step["id"])
        returned(world, step["id"])
    pressing = [put_card(world, f"reply:{n}", ask=f"Ask {n}", score=95)["step"] for n in range(4)]
    queue, _ = queue_ids(world)
    assert sorted(queue) == sorted(step["id"] for step in pressing)


def test_a_step_opened_right_after_its_return_keeps_its_place(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)["step"] for n in range(4)]
    for step in steps:
        returned(world, step["id"])
    assert hold(world, steps[3]["id"]) == {"held": True}
    pressing = put_card(world, "reply:1", ask="Ask", score=95)["step"]
    queue, ready = queue_ids(world)
    assert {steps[3]["id"], pressing["id"]} <= set(queue) and ready == [steps[2]["id"]]


def test_a_snooze_lets_the_hold_go(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)["step"] for n in range(4)]
    hold(world, steps[0]["id"])
    world.client.post(f"/api/steps/{steps[0]['id']}/snooze", json={"until": "2099-01-01T08:00:00Z"}, headers=world.user())
    world.client.post(f"/api/steps/{steps[0]['id']}/snooze", json={"until": None}, headers=world.user())
    for n in range(4):
        put_card(world, f"reply:{n}", ask=f"Ask {n}", score=95)
    queue, _ = queue_ids(world)
    assert steps[0]["id"] not in queue


def test_an_agent_cannot_yield_a_step_the_user_opened(world: World) -> None:
    for n in range(3):
        put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)
    opened = put_card(world, "weak", ask="Weak step", score=40)["step"]
    hold(world, opened["id"])
    put_card(world, "strong", ask="Strong step", score=48)
    yielded = agent_client(world).post(f"/api/steps/{opened['id']}/yield", json={}, headers=world.agent())
    assert yielded.status_code == 409 and "keeps its place" in yielded.text
    assert opened["id"] in queue_ids(world)[0]


def test_an_agent_cannot_yield_a_step_holding_an_unsent_draft(world: World) -> None:
    for n in range(3):
        put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)
    drafted = put_card(world, "weak", ask="Weak step", score=40)["step"]
    draft = {"id": "draft-1", "follows": [], "changes": [{"key": f"drafts/msg:step:{drafted['id']}", "value": '"half a reply"', "base": 0}]}
    assert world.client.post("/api/drafts", json=draft, headers=world.user()).status_code == 200
    put_card(world, "strong", ask="Strong step", score=48)
    yielded = agent_client(world).post(f"/api/steps/{drafted['id']}/yield", json={}, headers=world.agent())
    assert yielded.status_code == 409 and "has not sent" in yielded.text
    assert drafted["id"] in queue_ids(world)[0]


def test_a_press_that_arrives_after_the_snooze_holds_nothing(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - n)["step"] for n in range(4)]
    world.client.post(f"/api/steps/{steps[0]['id']}/snooze", json={"until": "2099-01-01T08:00:00Z"}, headers=world.user())
    assert hold(world, steps[0]["id"]) == {"held": False}


def test_moving_to_another_step_lets_the_step_left_give_way(world: World) -> None:
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - 10 * n)["step"] for n in range(4)]
    hold(world, steps[3]["id"])
    strong = put_card(world, "strong", ask="Strong step", score=45)["step"]
    assert queue_ids(world)[1] == [strong["id"]]
    hold(world, steps[0]["id"])
    queue, ready = queue_ids(world)
    assert strong["id"] in queue and ready == [steps[3]["id"]]


def test_a_step_holding_an_unsent_draft_keeps_its_place(world: World) -> None:
    # SPEC NEXT-54: the user moved on, but their words wait in the step's box.
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - 10 * n)["step"] for n in range(4)]
    hold(world, steps[3]["id"])
    draft = {"id": "draft-1", "follows": [], "changes": [{"key": f"drafts/msg:step:{steps[3]['id']}", "value": '"half a reply"', "base": 0}]}
    assert world.client.post("/api/drafts", json=draft, headers=world.user()).status_code == 200
    hold(world, steps[0]["id"])
    strong = put_card(world, "strong", ask="Strong step", score=95)["step"]
    queue, ready = queue_ids(world)
    assert strong["id"] in queue and steps[3]["id"] in queue and ready == [steps[2]["id"]]


def test_a_step_draft_that_is_not_words_holds_no_place_and_is_refused(world: World) -> None:
    # A page before the draft check could store `null` for a step's box; ranking reads it as an empty box.
    steps = [put_card(world, f"n{n}", ask=f"Step {n}", score=70 - 10 * n)["step"] for n in range(4)]
    conn = db.connect(world.db_path)
    with db.transaction(conn):
        conn.execute("INSERT INTO drafts (key, value, version, updated_at) VALUES (?, 'null', 1, '2026-12-01T08:00:00Z')",
                     (f"drafts/msg:step:{steps[3]['id']}",))
    strong = put_card(world, "strong", ask="Strong step", score=95)["step"]
    queue, ready = queue_ids(world)
    assert strong["id"] in queue and ready == [steps[3]["id"]]
    for value in ("null", "{}", "3"):
        change = {"key": f"drafts/msg:step:{steps[2]['id']}", "value": value, "base": 0}
        refused = world.client.post("/api/drafts", json={"id": f"draft-{value}", "follows": [], "changes": [change]},
                                    headers=world.user())
        assert refused.status_code == 400, value
