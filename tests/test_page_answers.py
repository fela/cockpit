"""A page shared with specific people saves its visitor's answers (SPEC API-9)."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cockpit import app as app_module
from cockpit import auth, cli, db, page_blobs, store
from tests.conftest import COOKIE_KEY, EMAIL, PUBLIC_ORIGIN, World
from tests.test_api import REPORT, add_page, agent_client, public_path, put_item, share, signed_in_visitor
from tests.test_browser_checks import script_runtime
from tests.test_cli import route_cli_to

KIM = "kim@example.org"


def shared_with_people(world: World, people: list[str]) -> tuple[dict, str]:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", REPORT).json()
    shared = share(world, page, "people", people)
    assert shared.status_code == 200, shared.text
    return shared.json(), public_path(shared.json())


def save_key(served: str) -> str:
    match = re.search(r'key = "([^"]+)"', served)
    assert match is not None
    return match.group(1)


def save(client: TestClient, path: str, key: str, data) -> object:
    return client.post(f"{path}/answers", content=json.dumps({"key": key, "data": data}),
                       headers={"content-type": "text/plain;charset=UTF-8", "origin": "null"})


def answers(world: World, page: dict) -> list[dict]:
    return world.client.get(f"/api/item-pages/{page['id']}/answers").json()["answers"]


def test_an_admitted_visitor_gets_the_helper_and_saves_answers_the_user_reads(world: World, monkeypatch,
                                                                              capsys) -> None:
    page, path = shared_with_people(world, ["Kim@Example.org", "ana.lee@gmail.com"])
    kim = signed_in_visitor(world, KIM)
    served = kim.get(path)
    assert served.status_code == 200
    url = f"{PUBLIC_ORIGIN}{path}/answers"
    # The page as it is, then the helper: who the visitor is, nothing saved yet, and where saves go.
    assert served.text.startswith(REPORT) and served.text.count("<script>") == REPORT.count("<script>") + 1
    assert f'visitor: "{KIM}", saved: JSON.parse("null")' in served.text and f'const url = "{url}"' in served.text
    assert "window.cockpit = Object.assign(window.cockpit || {}" in served.text
    # Only this response may reach anywhere, and only the save's own address.
    assert served.headers["content-security-policy"] == f"{app_module.PUBLIC_PAGE_CSP}; connect-src {url}"
    assert served.headers["cache-control"] == "no-store"

    data = {"choice": "b", "notes": ["one", "two"], "count": 3, "fine": True, "nothing": None}
    saved = save(kim, path, save_key(served.text), data)
    assert saved.status_code == 200, saved.text
    assert saved.headers["access-control-allow-origin"] == "*" and saved.headers["cache-control"] == "no-store"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", saved.json()["saved_at"])
    assert set(saved.json()) == {"saved_at"}

    # The next load hands the page what this visitor saved; another visitor sees only their own.
    again = kim.get(path).text
    assert f"saved: {app_module.script_parsed_json(data)}" in again
    ana = signed_in_visitor(world, "a.n.a.lee+x@googlemail.com").get(path).text
    assert 'visitor: "a.n.a.lee+x@googlemail.com", saved: JSON.parse("null")' in ana
    # The newest save replaces the one before, under the canonical address however Gmail spells it.
    assert save(kim, path, save_key(served.text), {"choice": "c"}).status_code == 200
    assert save(kim, path, save_key(ana), [1, "x"]).status_code == 200
    assert save(kim, path, save_key(ana), "final").status_code == 200

    listed = answers(world, page)
    assert sorted((answer["email"], json.dumps(answer["data"])) for answer in listed) == [
        ("analee@gmail.com", '"final"'), (KIM, '{"choice": "c"}')]
    assert all(set(answer) == {"email", "data", "saved_at"} for answer in listed)
    # A session reads them too, through the API and the CLI.
    agent_view = agent_client(world).get(f"/api/item-pages/{page['id']}/answers", headers=world.agent())
    assert agent_view.status_code == 200 and agent_view.json()["answers"] == listed
    route_cli_to(world, monkeypatch)
    assert cli.main(["page", "answers", str(page["id"])]) == 0
    assert json.loads(capsys.readouterr().out) == listed

    # Cockpit's own views of the page hand its script every visitor's answers.
    owner_script = app_module.owner_answers_script(listed)
    assert world.client.get(f"/pages/{page['id']}").text == REPORT + owner_script
    figure = world.client.get(f"/pages/{page['id']}/figure").text
    assert owner_script in figure and app_module.PAGE_CHOICES_SCRIPT in figure
    assert figure.index(app_module.PAGE_CHOICES_SCRIPT) < figure.index(owner_script)
    # An agent editing the page gets it as stored, without the answers.
    assert world.client.get(f"/api/item-pages/{page['id']}/html").text == REPORT


def test_the_list_of_pages_says_when_a_visitor_last_saved(world: World) -> None:
    page, path = shared_with_people(world, [KIM])
    assert [listed["answered_at"] for listed in world.client.get("/api/pages").json()["pages"]] == [None]
    kim = signed_in_visitor(world, KIM)
    saved = save(kim, path, save_key(kim.get(path).text), {"choice": "b"}).json()
    assert [listed["answered_at"] for listed in world.client.get("/api/pages").json()["pages"]] == [saved["saved_at"]]


def test_a_page_with_no_answers_shows_an_empty_list(world: World) -> None:
    item = put_item(world)
    page = add_page(world, item["id"], "app-pr", "Report", REPORT).json()
    assert answers(world, page) == []
    assert world.client.get(f"/pages/{page['id']}").text.endswith(
        '<script>window.cockpit = Object.assign(window.cockpit || {}, {answers: JSON.parse("[]")});</script>')
    assert world.client.get("/api/item-pages/999/answers").status_code == 404


def test_link_shared_pages_and_doors_get_no_helper(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    door = visitor.get(path)
    assert door.status_code == 401 and "cockpit" not in door.text
    assert door.headers["content-security-policy"] == app_module.PUBLIC_DOOR_CSP
    stranger = signed_in_visitor(world, "eve@example.net").get(path)
    assert stranger.status_code == 403 and "cockpit" not in stranger.text
    assert stranger.headers["content-security-policy"] == app_module.PUBLIC_DOOR_CSP

    share(world, page, "anyone")
    for client in (visitor, signed_in_visitor(world, KIM)):
        served = client.get(path)
        assert served.status_code == 200 and served.text == REPORT
        assert served.headers["content-security-policy"] == app_module.PUBLIC_PAGE_CSP


def test_a_save_needs_a_key_for_this_page_and_this_visitor(world: World) -> None:
    page, path = shared_with_people(world, [KIM, "lee@example.org"])
    other, other_path = shared_with_people(world, [KIM])
    kim = signed_in_visitor(world, KIM)
    key = save_key(kim.get(path).text)
    answers_key = auth.answers_key(COOKIE_KEY)
    later = int(time.time()) + 3600

    refused = {
        "forged": auth.answers_save_key(b"x" * 32, page["id"], KIM, later),
        "the visitor cookie's key": auth.answers_save_key(auth.visitor_key(COOKIE_KEY), page["id"], KIM, later),
        "expired": auth.answers_save_key(answers_key, page["id"], KIM, int(time.time()) - 1),
        "another page's": save_key(kim.get(other_path).text),
        "a visitor cookie": auth.visitor_cookie_value(auth.visitor_key(COOKIE_KEY), KIM, later),
        "altered": key[:-1] + ("0" if key[-1] != "0" else "1"),
        "empty": "",
    }
    encoded, expires, signature = key.split(".")
    lee = auth.answers_save_key(answers_key, page["id"], "lee@example.org", later).split(".")[0]
    refused["another visitor's address"] = f"{lee}.{expires}.{signature}"
    refused["a later expiry"] = f"{encoded}.{int(expires) + 1}.{signature}"
    for name, bad in refused.items():
        answer = save(kim, path, bad, {"x": 1})
        assert answer.status_code == 401, name
        assert answer.headers["access-control-allow-origin"] == "*"
    assert answers(world, page) == [] and answers(world, other) == []
    # The key alone is the credential: no cookie needed.
    bare = TestClient(world.client.app, base_url=PUBLIC_ORIGIN)
    assert save(bare, path, key, {"x": 1}).status_code == 200


def test_a_save_stops_when_the_visitor_is_taken_off_or_the_page_unshared(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM, "lee@example.org"])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)
    assert save(visitor, path, key, 1).status_code == 200

    share(world, page, "people", ["lee@example.org"])
    off = save(visitor, path, key, 2)
    assert off.status_code == 403 and off.headers["access-control-allow-origin"] == "*"
    share(world, page, "people", ["lee@example.org", KIM])
    assert save(visitor, path, key, 3).status_code == 200

    share(world, page, "anyone")
    assert save(visitor, path, key, 4).status_code == 404
    share(world, page, "me", [])
    assert save(visitor, path, key, 5).status_code == 404
    assert save(visitor, "/p/" + "a" * 43, key, 6).status_code == 404
    assert [answer["data"] for answer in answers(world, page)] == [3]
    # The user, who may open any page shared with people, saves too.
    share(world, page, "people", ["lee@example.org"])
    own = save_key(signed_in_visitor(world, EMAIL).get(path).text)
    assert save(visitor, path, own, "mine").status_code == 200


def test_a_save_refuses_a_malformed_or_oversized_body(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)

    def post(content: bytes):
        return visitor.post(f"{path}/answers", content=content, headers={"content-type": "text/plain"})

    for body in (b"", b"not json", b"[1]", b'{"key": 1, "data": 1}', b'{"key": "' + key.encode() + b'"}',
                 b'{"key": "' + key.encode() + b'", "data": 1, "more": 2}',
                 b'{"key": "' + key.encode() + b'", "data": NaN}',
                 b'{"key": "' + key.encode() + b'", "data": "\xff"}',
                 b'{"key": "' + key.encode() + b'", "data": ' + b"[" * 30_000 + b"]" * 30_000 + b"}"):
        answer = post(body)
        assert answer.status_code == 400, body[:60]
        assert answer.headers["access-control-allow-origin"] == "*"

    whole = post(b'{"key": "' + key.encode() + b'", "data": "' + b"x" * app_module.PUBLIC_ANSWERS_BODY_MAX + b'"}')
    assert whole.status_code == 413 and whole.headers["access-control-allow-origin"] == "*"
    # Stored, the answers hold at most 64 KB of JSON, which escapes every character outside ASCII.
    assert save(visitor, path, key, "x" * 65_534).status_code == 200
    assert save(visitor, path, key, "x" * 65_535).status_code == 413
    assert save(visitor, path, key, "\u00e9" * 11_000).status_code == 413
    assert [len(answer["data"]) for answer in answers(world, page)] == [65_534]


def test_the_public_host_takes_only_a_post_to_the_answers_address(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)
    for method, target in (("GET", f"{path}/answers"), ("PUT", f"{path}/answers"), ("OPTIONS", f"{path}/answers"),
                           ("POST", f"{path}/answers/"), ("POST", path), ("POST", "/p/short/answers"),
                           ("GET", f"/api/item-pages/{page['id']}/answers"), ("GET", f"/pages/{page['id']}"),
                           ("GET", f"/api/item-pages/{page['id']}/html")):
        answer = visitor.request(method, target, content=json.dumps({"key": key, "data": 1}))
        assert answer.status_code == 404 and answer.text == "Not found", (method, target)
    # Cockpit's own address doesn't take a save, even from the signed-in user.
    own = world.client.post(f"{path}/answers", content=json.dumps({"key": key, "data": 1}), headers=world.user())
    assert own.status_code == 404 and "access-control-allow-origin" not in own.headers
    assert answers(world, page) == []


def test_saved_answers_sit_safely_inside_the_pages_scripts(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    kim = signed_in_visitor(world, KIM)
    hostile = {"a": "</script><script>alert(1)</script>", "b": "<!--", "c": "\u2028\u2029", "d": "&amp;"}
    assert save(visitor, path, save_key(kim.get(path).text), hostile).status_code == 200
    for shown in (kim.get(path).text, world.client.get(f"/pages/{page['id']}").text,
                  world.client.get(f"/pages/{page['id']}/figure").text):
        tail = shown.removeprefix(REPORT)
        assert "</script><script>alert" not in tail and "<!--" not in tail and "&amp;" not in tail
        assert "\u2028" not in tail and "\u2029" not in tail
        assert "\\u003c/script\\u003e" in tail
    assert app_module.script_json(hostile) == (
        '{"a": "\\u003c/script\\u003e\\u003cscript\\u003ealert(1)\\u003c/script\\u003e", "b": "\\u003c!--", '
        '"c": "\\u2028\\u2029", "d": "\\u0026amp;"}'
    )
    assert json.loads(app_module.script_json(hostile)) == hostile
    assert answers(world, page)[0]["data"] == hostile


def test_answers_stay_through_an_update_and_go_with_the_page(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    assert save(visitor, path, save_key(signed_in_visitor(world, KIM).get(path).text), {"x": 1}).status_code == 200
    # An agent changes a shared page by stopping the sharing first; the user shares the new version again.
    agent = agent_client(world)
    assert share(world, page, "me", client=agent, headers=world.agent("app-pr")).status_code == 200
    updated = agent.put(f"/api/item-pages/{page['id']}", json={"title": "Now", "html": "<p>v2</p>"},
                        headers=world.agent("app-pr"))
    assert updated.status_code == 200, updated.text
    assert [answer["data"] for answer in answers(world, page)] == [{"x": 1}]
    assert share(world, updated.json(), "people").status_code == 200
    assert f"saved: {app_module.script_parsed_json({'x': 1})}" in signed_in_visitor(world, KIM).get(path).text

    assert agent_client(world).delete(f"/api/item-pages/{page['id']}", headers=world.agent("app-pr")).status_code == 200
    conn = db.connect(world.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM page_answers").fetchone()[0] == 0
    finally:
        conn.close()


def test_the_save_key_is_signed_for_one_page_and_expires() -> None:
    key = auth.answers_key(COOKIE_KEY)
    assert key not in {COOKIE_KEY, auth.visitor_key(COOKIE_KEY)}
    value = auth.answers_save_key(key, 7, KIM, 2_000_000_000)
    assert auth.answers_save_key_email(value, key, 7, 1_999_999_999) == KIM
    assert auth.answers_save_key_email(value, key, 7, 2_000_000_000) is None
    assert auth.answers_save_key_email(value, key, 8, 1_999_999_999) is None
    assert auth.answers_save_key_email(value, COOKIE_KEY, 7, 1_999_999_999) is None
    for junk in ("", "x", "a.b.c", value + "0"):
        assert auth.answers_save_key_email(junk, key, 7, 1_999_999_999) is None


def nested(depth: int) -> object:
    """A value inside `depth` arrays and objects, taking turns."""
    value: object = "deep"
    for level in range(depth):
        value = [value] if level % 2 else {"in": value}
    return value


def test_a_refused_save_takes_no_write_lock_and_no_save_restores_the_page(world: World, visitor: TestClient,
                                                                         monkeypatch) -> None:
    page, path = shared_with_people(world, [KIM])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)

    def restored(*_) -> None:
        raise AssertionError("a save read the page's HTML")

    monkeypatch.setattr(page_blobs, "restored", restored)
    monkeypatch.setattr(store, "shared_page", restored)
    opened = []
    transaction = db.transaction

    def counted(conn):
        opened.append(conn)
        return transaction(conn)

    monkeypatch.setattr(db, "transaction", counted)
    answers_key = auth.answers_key(COOKIE_KEY)
    later = int(time.time()) + 3600
    for bad, status in ((auth.answers_save_key(b"x" * 32, page["id"], KIM, later), 401),
                        (auth.answers_save_key(answers_key, page["id"], KIM, int(time.time()) - 1), 401),
                        (auth.answers_save_key(answers_key, page["id"], "eve@example.net", later), 403)):
        assert save(visitor, path, bad, {"x": 1}).status_code == status
    assert save(visitor, "/p/" + "a" * 43, key, {"x": 1}).status_code == 404
    assert save(visitor, path, key, nested(33)).status_code == 400
    assert opened == []
    assert save(visitor, path, key, {"x": 1}).status_code == 200
    assert len(opened) == 1
    assert [answer["data"] for answer in answers(world, page)] == [{"x": 1}]


@pytest.mark.parametrize(("change", "status"), [
    ("DELETE FROM item_page_people WHERE page_id = ? AND email = 'kim@example.org'", 403),
    ("UPDATE item_pages SET access = 'anyone' WHERE id = ?", 404),
    (f"UPDATE item_pages SET public_token = '{secrets.token_urlsafe(32)}' WHERE id = ?", 404),
], ids=["taken off the list", "shared with anyone", "new link"])
def test_a_save_checks_the_page_again_inside_the_write_lock(world: World, visitor: TestClient, monkeypatch,
                                                            change: str, status: int) -> None:
    page, path = shared_with_people(world, [KIM, "lee@example.org"])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)
    lookup = store.shared_page_access
    looked_up = []

    # The user changes the page between the first check and the write.
    def then_changed(conn, token):
        found = lookup(conn, token)
        if not looked_up:
            other = db.connect(world.db_path)
            try:
                other.execute(change, (page["id"],))
            finally:
                other.close()
        looked_up.append(conn.in_transaction)
        return found

    monkeypatch.setattr(store, "shared_page_access", then_changed)
    refused = save(visitor, path, key, {"x": 1})
    assert refused.status_code == status and looked_up == [False, True]
    assert answers(world, page) == []


def test_every_answer_a_save_takes_reads_back_and_one_that_would_not_is_refused(world: World, visitor: TestClient,
                                                                               monkeypatch, capsys) -> None:
    page, path = shared_with_people(world, [KIM])
    kim = signed_in_visitor(world, KIM)
    key = save_key(kim.get(path).text)
    # Half of an emoji's surrogate pair, which UTF-8 can't encode, in a value and a key.
    half = {"half": "\ud83d", "whole": "\U0001f600", "end\udc00": 1}
    assert save(visitor, path, key, half).status_code == 200

    listed = world.client.get(f"/api/item-pages/{page['id']}/answers")
    assert listed.status_code == 200 and listed.content.isascii()
    assert listed.headers["content-type"] == "application/json"
    assert [answer["data"] for answer in listed.json()["answers"]] == [half]
    route_cli_to(world, monkeypatch)
    assert cli.main(["page", "answers", str(page["id"])]) == 0
    assert json.loads(capsys.readouterr().out) == listed.json()["answers"]
    for shown in (world.client.get(f"/pages/{page['id']}"), world.client.get(f"/pages/{page['id']}/figure"),
                  kim.get(path)):
        assert shown.status_code == 200 and "\\\\ud83d" in shown.text

    # 32 arrays and objects deep is the most; an answer always comes back with its own and the list's around it.
    assert save(visitor, path, key, nested(32)).status_code == 200
    deep = save(visitor, path, key, nested(33))
    assert deep.status_code == 400 and deep.headers["access-control-allow-origin"] == "*"
    assert deep.json()["detail"] == "saved answers nest at most 32 arrays and objects deep"
    assert [answer["data"] for answer in answers(world, page)] == [nested(32)]
    # A number past a double's range would read back as Infinity, which JSON doesn't have.
    for number in (b"1e400", b"-1e400", b"[1, 2e999]", b"1" + b"0" * 309, b'{"n": [-1' + b"0" * 309 + b"]}"):
        refused = visitor.post(f"{path}/answers", content=b'{"key": "' + key.encode() + b'", "data": ' + number + b"}",
                               headers={"content-type": "text/plain"})
        assert refused.status_code == 400, number
        assert refused.json()["detail"] == "saved answers hold only numbers in the range of a double"
        assert [answer["data"] for answer in answers(world, page)] == [nested(32)]
    widest = [sys.float_info.max, -int(sys.float_info.max), True]
    assert save(visitor, path, key, widest).status_code == 200
    assert [answer["data"] for answer in answers(world, page)] == [widest]
    assert kim.get(path).status_code == 200 and world.client.get(f"/pages/{page['id']}").status_code == 200


def test_answers_reach_the_pages_scripts_through_json_parse(world: World, visitor: TestClient, tmp_path: Path) -> None:
    page, path = shared_with_people(world, [KIM])
    kim = signed_in_visitor(world, KIM)
    # In an object literal, `__proto__` would set the object's prototype; JSON.parse makes it an ordinary key.
    data = {"__proto__": {"admin": True}, "x": 1}
    assert save(visitor, path, save_key(kim.get(path).text), data).status_code == 200
    listed = answers(world, page)
    owner = app_module.owner_answers_script(listed)
    assert owner == ("<script>window.cockpit = Object.assign(window.cockpit || {}, {answers: JSON.parse("
                     + app_module.script_json(json.dumps(listed)) + ")});</script>")
    assert world.client.get(f"/pages/{page['id']}").text == REPORT + owner
    served = kim.get(path).text
    assert f"saved: JSON.parse({app_module.script_json(json.dumps(data))})" in served

    runtime = script_runtime()
    if runtime is None:
        pytest.skip("neither node nor bun is installed")
    visitor_script = served[served.rindex("<script>"):]
    check = tmp_path / "check.js"
    check.write_text(
        "globalThis.window = {};\n"
        + owner.removeprefix("<script>").removesuffix("</script>") + "\n"
        + visitor_script.removeprefix("<script>").removesuffix("</script>") + "\n"
        + "const read = [window.cockpit.answers[0].data, window.cockpit.saved];\n"
        + "console.log(JSON.stringify(read.map(value => [Object.hasOwn(value, '__proto__'),"
        + " Object.getPrototypeOf(value) === Object.prototype, value.admin === undefined, value.__proto__.admin])));\n"
    )
    done = subprocess.run([runtime, str(check)], capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [[True, True, True, True], [True, True, True, True]]


def test_the_body_reader_holds_at_most_one_byte_past_the_limit(world: World, visitor: TestClient) -> None:
    limit = app_module.PUBLIC_ANSWERS_BODY_MAX

    class Streamed:
        async def stream(self):
            yield b"x" * 10
            yield b"y" * (4 * limit)
            raise AssertionError("read on past the limit")

    content = asyncio.run(app_module._answers_body(Streamed()))  # ty: ignore[invalid-argument-type]
    assert len(content) == limit + 1 and content == b"x" * 10 + b"y" * (limit - 9)

    page, path = shared_with_people(world, [KIM])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)
    chunked = visitor.post(f"{path}/answers", content=iter([b'{"key": "' + key.encode() + b'", "data": "',
                                                           b"x" * limit, b"x" * limit, b'"}']),
                           headers={"content-type": "text/plain"})
    assert chunked.status_code == 413 and chunked.headers["access-control-allow-origin"] == "*"
    assert answers(world, page) == []


def test_gmail_spellings_of_one_address_save_to_one_row(world: World, visitor: TestClient, monkeypatch) -> None:
    page, path = shared_with_people(world, ["ana.lee@gmail.com"])
    first = save_key(signed_in_visitor(world, "Ana.Lee+one@Gmail.com").get(path).text)
    # A key made at another time, for another spelling.
    monkeypatch.setattr(auth, "ANSWERS_KEY_MAX_AGE", auth.ANSWERS_KEY_MAX_AGE - 60)
    second = save_key(signed_in_visitor(world, "a.n.a.l.e.e@googlemail.com").get(path).text)
    assert first != second
    assert save(visitor, path, first, "one").status_code == 200
    assert save(visitor, path, second, "two").status_code == 200
    assert [(answer["email"], answer["data"]) for answer in answers(world, page)] == [("analee@gmail.com", "two")]


def test_a_save_to_a_removed_page_finds_nothing(world: World, visitor: TestClient) -> None:
    page, path = shared_with_people(world, [KIM])
    key = save_key(signed_in_visitor(world, KIM).get(path).text)
    assert save(visitor, path, key, 1).status_code == 200
    assert world.client.delete(f"/api/item-pages/{page['id']}", headers=world.user()).status_code == 200
    removed = save(visitor, path, key, 2)
    assert removed.status_code == 404 and removed.text == app_module.PUBLIC_PAGE_GONE
