"""A task's picture (SPEC NEXT-68): the item's cover image and the user's Hide picture."""

from __future__ import annotations

import pytest

from cockpit import db, store
from tests.conftest import World
from tests.test_api import PNG, add_image, agent_client, put_item, state_item


@pytest.fixture
def conn(world: World):
    connection = db.connect(world.db_path)
    yield connection
    connection.close()


def test_the_migration_adds_the_picture_columns_and_the_drawings_table(conn) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(items)")}
    assert {"cover_image_id", "cover_hidden"} <= columns
    assert {row[1] for row in conn.execute("PRAGMA table_info(cover_drawings)")} == {
        "id", "item_id", "started_at", "finished_at", "error"
    }


def test_an_agent_makes_an_image_the_items_picture_and_the_state_shows_it(world: World) -> None:
    item = put_item(world)
    image = add_image(world, item["id"], PNG, "image/png").json()
    assert state_item(world, item["id"])["cover_image_id"] is None
    response = agent_client(world).post(f"/api/item-images/{image['id']}/cover", headers=world.agent())
    assert response.status_code == 200, response.text
    assert response.json() == {"item_id": item["id"], "cover_image_id": image["id"]}
    shown = state_item(world, item["id"])
    assert (shown["cover_image_id"], shown["cover_hidden"]) == (image["id"], 0)
    # Removing the image takes the picture away with it.
    assert world.client.delete(f"/api/item-images/{image['id']}", headers=world.user()).status_code == 200
    assert state_item(world, item["id"])["cover_image_id"] is None
    assert agent_client(world).post("/api/item-images/999/cover", headers=world.agent()).status_code == 404


def test_only_the_user_hides_and_shows_the_picture(world: World) -> None:
    item = put_item(world)
    refused = agent_client(world).put("/api/items", json={"key": item["key"], "title": "PR 10", "cover_hidden": True},
                                      headers=world.agent())
    assert refused.status_code == 403, refused.text
    for hidden in (True, False):
        response = world.client.patch(f"/api/items/{item['id']}", json={"cover_hidden": hidden}, headers=world.user())
        assert response.status_code == 200, response.text
        assert bool(state_item(world, item["id"])["cover_hidden"]) is hidden


def test_a_merged_tasks_picture_goes_to_the_task_it_joined(world: World, conn) -> None:
    main = put_item(world, key="note:main", title="Main")["id"]
    side = put_item(world, key="note:side", title="Side")["id"]
    image = add_image(world, side, PNG, "image/png").json()["id"]
    store.set_item_cover(conn, image, "agent:other")
    store.merge_item(conn, side, main, "Both are the same task.", "agent:other")
    assert [tuple(row) for row in conn.execute(
        "SELECT id, cover_image_id FROM items WHERE id IN (?, ?) ORDER BY id", (main, side)
    )] == [(main, image), (side, None)]
