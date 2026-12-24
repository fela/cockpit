from __future__ import annotations

import dataclasses
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from cockpit import cli, config, db, flashcards, flashcards_part, parts, sessions, snooze_words, views
from cockpit.app import create_app
from tests.conftest import ORIGIN, World, build_every_route
from tests.test_api import put_item
from tests.test_cli import route_cli_to
from tests.test_parts import client

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
ZONE = ZoneInfo("Europe/Amsterdam")
SESSION_KEY = "note:flashcards-session"
# The decks whose new cards come without the daily limit, as the setup lists them.
UNLIMITED = frozenset({"history", "notes"})


def card_text(card_id: str, deck: str, *, status: str = "active", created: str = "2026-12-01T10:00:00Z",
              confirmed: str = "", front: str = "Who founded *Rome*?", back: str = "Romulus.", why: str = "",
              more: str = "", tags: str = "[]") -> str:
    explanation = f"\n## Explanation\n\n{why}\n" if why else ""
    return (f"---\nid: {card_id}\ndeck: {deck}\ntype: basic\ntags: {tags}\nstatus: {status}\ncreated: {created}\n"
            f"confirmed: {confirmed}\nrelated: []\n---\n\n## Front\n\n{front}\n\n## Back\n\n{back}\n{more}{explanation}")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def write_card(repo: Path, card_id: str, deck: str = "history", **fields) -> Path:
    path = repo / "cards" / deck / f"{card_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(card_text(card_id, deck, **fields), encoding="utf-8")
    git(repo, "add", "--", str(path.relative_to(repo)))
    git(repo, "commit", "-q", "-m", f"Add {card_id}")
    return path


@pytest.fixture
def cards(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "flashcards"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "commit", "-q", "--allow-empty", "-m", "Start")
    setup = config.setup()
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, flashcards=config.FlashcardsSetup(
        cards=repo, unlimited_decks=UNLIMITED, change_item=SESSION_KEY)))
    return repo


@pytest.fixture
def fc_world(cards: Path, request) -> World:
    """The world, built once the cards repo is in place, since the part reads it when the app starts."""
    return request.getfixturevalue("world")


def test_every_flashcard_route_builds_as_fastapi_builds_it(fc_world: World) -> None:
    """The app a server with a cards repository starts: the other startup tests run without one."""
    assert {"/api/flashcards/review", "/api/flashcards/settings", "/cards"} <= build_every_route(fc_world.client.app)


def board(world: World) -> dict:
    response = world.client.get("/api/state", headers=world.user())
    assert response.status_code == 200, response.text
    return response.json()["flashcards"]


def test_the_page_worker_reads_the_flashcards_and_the_server_reads_no_card_file(fc_world: World, cards: Path,
                                                                                monkeypatch) -> None:
    write_card(cards, "founding-date", confirmed="2026-12-01T10:00:00Z")
    inline = board(fc_world)
    assert "founding-date" in json.dumps(inline)
    pool = views.Pool(config.SETUP_PATH, parts.PACKAGE, sessions.PROJECTS_DIR)
    try:
        app = create_app(fc_world.settings, fc_world.deliverer, fc_world.cache, fc_world.spend_index,
                         fc_world.codex_index, parts.installed(), pool.read)
        browser = TestClient(app, base_url=ORIGIN)
        browser.cookies = fc_world.client.cookies

        def read_here(self: flashcards.Deck) -> dict:
            raise AssertionError("the server's own thread read the card files")

        monkeypatch.setattr(flashcards.Deck, "cards", read_here)
        assert browser.get("/api/state", headers=fc_world.user()).json()["flashcards"] == inline
        write_card(cards, "founding-date", confirmed="2026-12-01T10:00:00Z", status="suspended")
        # Either worker may answer, and each keeps a deck of its own.
        for _ in range(4):
            assert "founding-date" not in json.dumps(browser.get("/api/state", headers=fc_world.user()).json()["flashcards"])
        assert "flashcards" not in browser.get("/api/state", headers=fc_world.agent()).json()
    finally:
        pool.stop()


def test_the_flashcards_module_imports_without_the_web_app() -> None:
    code = "import sys, cockpit.flashcards; print(sorted({'cockpit.app', 'fastapi', 'pydantic'} & set(sys.modules)))"
    assert subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True).stdout == "[]\n"


def fsrs(state: int, due: datetime, last: datetime | None = None) -> dict:
    return {"stability": 2.0, "difficulty": 5.0, "state": state, "dueAt": flashcards.iso(due),
            "lastReviewAt": last and flashcards.iso(last), "reps": 1, "lapses": 0}


def review_body(card_id: str, **fields) -> dict:
    return {"card_id": card_id, "rating": 3, "reveal_ms": 2000, "rate_ms": 800, "state_before": None,
            "state_after": fsrs(2, datetime.now(UTC) + timedelta(days=3), datetime.now(UTC)), "shown_in": "between_steps",
            "card_version": 1, "looks_good": False, "comment": None, "answer": None, "reviewed_at": flashcards.iso(datetime.now(UTC))} | fields


def post(world: World, path: str, body: dict, status: int = 200) -> dict:
    response = world.client.post(f"/api/flashcards/{path}", json=body, headers=world.user())
    assert response.status_code == status, response.text
    return response.json()


def later() -> str:
    """An event time past the last rating's, which is to the second like the events' own."""
    return (datetime.now(UTC) + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")


def finish_steps(world: World, first: int, count: int) -> None:
    conn = db.connect(world.db_path)
    try:
        with db.transaction(conn):
            for step_id in range(first, first + count):
                conn.execute("INSERT INTO events (at, actor, kind, step_id) VALUES (?, 'user', 'step.done', ?)",
                             (later(), step_id))
    finally:
        conn.close()


def test_parse_reads_sections_and_refuses_bad_files(cards: Path) -> None:
    path = write_card(cards, "founding-date", front="Why the *Tiber*?", back="Zero start.", why="Early steps.",
                      confirmed="2026-12-02T09:00:00+01:00")
    card = flashcards.parse(cards, path)
    assert (card.id, card.deck, card.path, card.status) == ("founding-date", "history", "cards/history/founding-date.md", "active")
    assert card.confirmed == datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    assert (card.versions, card.explanation) == ((("Why the *Tiber*?", "Zero start."),), "Early steps.")
    path.write_text(card_text("other-id", "history"), encoding="utf-8")
    with pytest.raises(flashcards.CardError, match="must match"):
        flashcards.parse(cards, path)
    path.write_text(card_text("founding-date", "history", back=""), encoding="utf-8")
    with pytest.raises(flashcards.CardError, match="Front and Back"):
        flashcards.parse(cards, path)
    path.write_text(card_text("founding-date", "history", created="2026-12-01T10:00:00"), encoding="utf-8")
    with pytest.raises(flashcards.CardError, match="no time zone"):
        flashcards.parse(cards, path)
    path.write_text(card_text("founding-date", "history", status="acitve"), encoding="utf-8")
    with pytest.raises(flashcards.CardError, match="status 'acitve' is not one of draft, active, suspended, dropped"):
        flashcards.parse(cards, path)


def test_a_card_with_an_unknown_status_is_left_out_and_the_cards_page_still_lists_the_rest(fc_world: World, cards: Path,
                                                                                             caplog) -> None:
    write_card(cards, "status-typo", status="acitve")
    write_card(cards, "founding-date")
    response = fc_world.client.get("/api/flashcards/cards", headers=fc_world.user())
    assert response.status_code == 200, response.text
    assert [card["id"] for card in response.json()["cards"]] == ["founding-date"]
    assert "status-typo.md is left out of reviews: status 'acitve'" in caplog.text


def test_a_card_deleted_between_the_listing_and_its_read_is_left_out(cards: Path, monkeypatch) -> None:
    write_card(cards, "founding-date")
    listed = [*sorted(cards.glob("cards/*/*.md")), cards / "cards" / "history" / "deleted.md"]
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter(listed))
    assert list(flashcards.Deck(cards).cards()) == ["founding-date"]


def test_a_card_gone_at_its_read_is_read_again_once_it_is_back(cards: Path, monkeypatch) -> None:
    write_card(cards, "founding-date")
    deck = flashcards.Deck(cards)
    parse = flashcards.parse

    def gone(repo: Path, path: Path) -> flashcards.Card:
        raise FileNotFoundError(path)

    monkeypatch.setattr(flashcards, "parse", gone)
    assert deck.cards() == {}
    monkeypatch.setattr(flashcards, "parse", parse)
    assert list(deck.cards()) == ["founding-date"]


def test_an_id_two_decks_share_is_left_out_until_one_copy_is_gone(cards: Path, caplog) -> None:
    write_card(cards, "same", deck="history")
    write_card(cards, "same", deck="notes")
    write_card(cards, "other")
    deck = flashcards.Deck(cards)
    assert list(deck.cards()) == ["other"]
    # Read again, the clash is still there but logged only once.
    assert list(deck.cards()) == ["other"]
    clashes = [record for record in caplog.records if "flashcard id same is left out" in record.getMessage()]
    assert len(clashes) == 1 and clashes[0].levelname == "ERROR"
    assert "cards/history/same.md" in clashes[0].getMessage() and "cards/notes/same.md" in clashes[0].getMessage()
    third = write_card(cards, "same", deck="spanish")
    assert list(deck.cards()) == ["other"]
    assert "spanish/same.md" in caplog.records[-1].getMessage()
    third.unlink()
    git(cards, "rm", "-q", "--", "cards/notes/same.md")
    assert sorted(deck.cards()) == ["other", "same"] and deck.card("same").deck == "history"


def test_a_rating_for_a_shared_id_writes_nothing_and_the_history_comes_back_with_the_card(fc_world: World,
                                                                                          cards: Path) -> None:
    write_card(cards, "same")
    post(fc_world, "review", review_body("same"))
    write_card(cards, "same", deck="notes")
    assert "same" not in [card["id"] for card in fc_world.client.get(
        "/api/flashcards/cards", headers=fc_world.user()).json()["cards"]]
    post(fc_world, "review", review_body("same"), status=404)
    conn = db.connect(fc_world.db_path)
    assert conn.execute("SELECT COUNT(*) FROM flashcard_reviews WHERE card_id = 'same'").fetchone()[0] == 1
    git(cards, "rm", "-q", "--", "cards/notes/same.md")
    listed = {card["id"]: card for card in fc_world.client.get("/api/flashcards/cards", headers=fc_world.user()).json()["cards"]}
    assert listed["same"]["deck"] == "history" and listed["same"]["state"]["state"] == 2


def test_parse_reads_numbered_versions_and_refuses_gaps(cards: Path) -> None:
    path = write_card(cards, "founding-date", more="\n## Front 2\n\nSecond?\n\n## Back 2\n\nTwo.\n\n## Front 3\n\nThird?\n\n"
                      "## Back 3\n\nThree.\n", why="Shared.")
    card = flashcards.parse(cards, path)
    assert card.versions == (("Who founded *Rome*?", "Romulus."), ("Second?", "Two."), ("Third?", "Three."))
    assert card.explanation == "Shared."
    for more, error in [("\n## Front 2\n\nSecond?\n", "Front 2 and Back 2"),
                        ("\n## Front 3\n\nThird?\n\n## Back 3\n\nThree.\n", "Back 3, Front 3: versions"),
                        ("\n## Front 1\n\nOne?\n\n## Back 1\n\nOne.\n", "Back 1, Front 1: versions")]:
        path.write_text(card_text("founding-date", "history", more=more), encoding="utf-8")
        with pytest.raises(flashcards.CardError, match=error):
            flashcards.parse(cards, path)


def test_reviews_show_the_versions_in_turn_and_log_which(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh", more="\n## Front 2\n\nSecond?\n\n## Back 2\n\nTwo.\n")
    item = put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    [shown] = board(fc_world)["cards"]
    assert (shown["version"], shown["front"]) == (1, "<p>Who founded <em>Rome</em>?</p>\n")
    due_now = fsrs(2, datetime.now(UTC) - timedelta(minutes=1), datetime.now(UTC))
    post(fc_world, "review", review_body("fresh", state_after=due_now, rating=2, comment="Too long."))
    [shown] = board(fc_world)["cards"]
    assert (shown["version"], shown["front"], shown["back"]) == (2, "<p>Second?</p>\n", "<p>Two.</p>\n")
    # Waiting lists a snoozed card with the question it showed.
    until = flashcards.iso(datetime.now(UTC) + timedelta(hours=2))
    post(fc_world, "snooze", {"card_id": "fresh", "until": until, "ends": None})
    assert board(fc_world)["snoozed"][0]["front"] == "<p>Second?</p>\n"
    post(fc_world, "snooze", {"card_id": "fresh", "until": None, "ends": until})
    post(fc_world, "review", review_body("fresh", state_before=due_now, state_after=due_now, card_version=2))
    assert board(fc_world)["cards"][0]["version"] == 1
    # A rating a page queued before versions existed is saved, with the version unknown.
    legacy = review_body("fresh", state_before=due_now, state_after=due_now)
    del legacy["card_version"]
    post(fc_world, "review", legacy)
    conn = db.connect(fc_world.db_path)
    try:
        assert [row[0] for row in conn.execute("SELECT card_version FROM flashcard_reviews ORDER BY id")] == [1, 2, None]
        message = conn.execute("SELECT * FROM messages ORDER BY id DESC").fetchone()
    finally:
        conn.close()
    assert message["item_id"] == item["id"]
    assert message["text"].startswith("Flashcard change request for `fresh` (cards/history/fresh.md), shown as "
                                      "version 1, rated Hard:")
    one = flashcards.Card(id="x", deck="d", path="p", status="active", created=NOW, confirmed=None,
                          versions=(("Q", "A"),), explanation="", tags=())
    assert "shown as version 3," in flashcards.change_request(one, 3, 1, "Gone?")
    assert "shown as" not in flashcards.change_request(one, 1, 1, "Fine.")


def test_board_orders_due_cards_and_paces_them(cards: Path, tmp_path: Path) -> None:
    write_card(cards, "old-new", created="2026-11-01T10:00:00Z")
    write_card(cards, "young-new", created="2026-12-02T10:00:00Z", front="<b>raw</b> [x](javascript:alert(1))")
    write_card(cards, "later", created="2026-12-04T10:00:00Z")
    write_card(cards, "gone", status="dropped", created="2026-11-01T10:00:00Z")
    write_card(cards, "seeded", confirmed="2026-12-02T08:00:00Z")
    write_card(cards, "relearning", confirmed="2026-11-02T08:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    deck = flashcards.Deck(cards)
    conn.execute("INSERT INTO flashcard_states VALUES ('relearning', ?, '', '')",
                 (flashcards.json.dumps(fsrs(3, NOW - timedelta(minutes=1), NOW - timedelta(minutes=11))),))
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)
    assert [card["id"] for card in shown["cards"]] == ["relearning", "old-new", "young-new"]
    assert shown["due"] == 3 and shown["seed"] == [{"id": "seeded", "confirmed": "2026-12-02T08:00:00.000Z"}]
    assert shown["cards"][2]["front"] == "<p>&lt;b&gt;raw&lt;/b&gt; [x](javascript:alert(1))</p>\n"
    assert shown["cards"][1]["new"] is True and shown["cards"][0]["new"] is False
    assert (shown["base"], shown["pace"], shown["shift"], shown["ready"], shown["steps"]) == (3, 3, 0, True, None)

    # Paused: only the card mid-session is ready; a later rating restarts the step count.
    db.kv_set(conn, flashcards.SETTINGS_KEY, {"shift": 1, "paused_until": flashcards.iso(NOW + timedelta(hours=1))})
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)
    assert (shown["pace"], shown["ready"], shown["paused_until"]) == (2, True, flashcards.iso(NOW + timedelta(hours=1)))
    conn.execute("DELETE FROM flashcard_states")
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)
    assert shown["ready"] is False
    db.kv_set(conn, flashcards.SETTINGS_KEY, {"shift": 2, "paused_until": flashcards.iso(NOW - timedelta(hours=1))})
    db.kv_set(conn, flashcards.COUNTED_KEY, db.now_iso())
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)
    assert (shown["pace"], shown["paused_until"], shown["ready"]) == (1, None, False)
    # Back to back: a card is ready with no step finished since the last rating, whatever the shift and due count.
    db.kv_set(conn, flashcards.SETTINGS_KEY, {"shift": -3, "paused_until": None, "back_to_back": True})
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)
    assert (shown["pace"], shown["ready"], shown["back_to_back"]) == (0, True, True)
    db.kv_set(conn, flashcards.SETTINGS_KEY, {"shift": 2, "paused_until": None})
    conn.execute("INSERT INTO events (at, actor, kind, step_id) VALUES (?, 'user', 'step.done', 7)", (later(),))
    conn.execute("INSERT INTO events (at, actor, kind, step_id) VALUES (?, 'agent', 'step.done', 8)", (later(),))
    assert flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["ready"] is True


def test_board_renders_each_card_text_once_and_shows_an_edited_card_new(cards: Path, tmp_path: Path,
                                                                        monkeypatch) -> None:
    path = write_card(cards, "rome", why="Twins.")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    deck = flashcards.Deck(cards)
    rendered: list[str] = []
    render = flashcards._markdown.render
    monkeypatch.setattr(flashcards._markdown, "render", lambda text: rendered.append(text) or render(text))
    flashcards._html.cache_clear()
    first = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"][0]
    assert flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"][0] == first
    assert sorted(rendered) == ["Romulus.", "Twins.", "Who founded *Rome*?"]
    path.write_text(card_text("rome", "history", why="Twins.", back="Romulus and Remus."), encoding="utf-8")
    edited = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"][0]
    assert (edited["front"], edited["back"]) == (first["front"], "<p>Romulus and Remus.</p>\n")
    assert rendered[3:] == ["Romulus and Remus."]


def test_a_learning_card_from_an_earlier_session_waits_for_the_pace(cards: Path, tmp_path: Path) -> None:
    # Rated Again last night and due a minute later: the morning after, it is a due card like any other. A card rated
    # minutes ago comes first, and it too waits for the pace, so Fewer holds right after cards back to back.
    write_card(cards, "last-night", confirmed="2026-11-02T08:00:00Z")
    write_card(cards, "just-now", confirmed="2026-11-02T08:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    conn.execute("INSERT INTO flashcard_states VALUES ('last-night', ?, '', '')",
                 (flashcards.json.dumps(fsrs(3, NOW - timedelta(hours=14), NOW - timedelta(hours=14, minutes=1))),))
    db.kv_set(conn, flashcards.COUNTED_KEY, db.now_iso())
    shown = flashcards.board(conn, flashcards.Deck(cards).cards(), NOW, ZONE, UNLIMITED)
    assert ([card["id"] for card in shown["cards"]], shown["ready"]) == (["last-night"], False)
    conn.execute("INSERT INTO flashcard_states VALUES ('just-now', ?, '', '')",
                 (flashcards.json.dumps(fsrs(3, NOW - timedelta(minutes=1), NOW - timedelta(minutes=11))),))
    shown = flashcards.board(conn, flashcards.Deck(cards).cards(), NOW, ZONE, UNLIMITED)
    assert ([card["id"] for card in shown["cards"]], shown["ready"]) == (["just-now", "last-night"], False)


def test_board_sends_cards_mid_session_coming_due_soon(cards: Path, tmp_path: Path) -> None:
    for card_id in ("soon", "sooner", "later", "review-soon"):
        write_card(cards, card_id, confirmed="2026-11-02T08:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    states = {"soon": fsrs(1, NOW + timedelta(minutes=2), NOW - timedelta(minutes=3)),
              "sooner": fsrs(3, NOW + timedelta(seconds=5), NOW - timedelta(minutes=5)),
              "later": fsrs(1, NOW + timedelta(minutes=20), NOW - timedelta(minutes=1)),
              "review-soon": fsrs(2, NOW + timedelta(minutes=2), NOW - timedelta(days=4))}
    for card_id, state in states.items():
        conn.execute("INSERT INTO flashcard_states VALUES (?, ?, '', '')", (card_id, flashcards.json.dumps(state)))
    # The page counts a card mid-session once its due time passes, before it reads the state again (FLASH-17).
    shown = flashcards.board(conn, flashcards.Deck(cards).cards(), NOW, ZONE, UNLIMITED)
    assert (shown["cards"], shown["due"], shown["ready"]) == ([], 0, False)
    assert [(card["id"], card["state"]["dueAt"]) for card in shown["coming"]] == [
        ("sooner", states["sooner"]["dueAt"]), ("soon", states["soon"]["dueAt"])]
    shown = flashcards.board(conn, flashcards.Deck(cards).cards(), NOW + timedelta(minutes=12), ZONE, UNLIMITED)
    assert [card["id"] for card in shown["cards"]] == ["sooner", "soon", "review-soon"]
    assert [card["id"] for card in shown["coming"]] == ["later"]
    assert shown["woken"] is None


def mixed_world(cards: Path, tmp_path: Path) -> tuple[sqlite3.Connection, flashcards.Deck]:
    due = {"es-g1": ("spanish", "lang::es::grammar", 60), "es-g2": ("spanish", "lang::es::grammar", 50),
           "es-v1": ("spanish", "lang::es::vocab", 40), "es-v2": ("spanish", "lang::es::vocab", 30),
           "rome-a": ("history", "history::dates", 20), "rome-b": ("history", "history::rome", 10),
           "it-a": ("italian", "lang::it::idiom", 5)}
    for card_id, (deck, tag, _) in due.items():
        write_card(cards, card_id, deck=deck, confirmed="2026-11-02T08:00:00Z", tags=f"[{tag}, needs::text]")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    for card_id, (_, _, minutes) in due.items():
        conn.execute("INSERT INTO flashcard_states VALUES (?, ?, '', '')", (card_id, flashcards.json.dumps(
            fsrs(2, NOW - timedelta(minutes=minutes), NOW - timedelta(days=5)))))
    return conn, flashcards.Deck(cards)


def shown_ids(conn: sqlite3.Connection, deck: flashcards.Deck) -> list[str]:
    return [card["id"] for card in flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"]]


def test_due_cards_take_turns_by_deck_and_by_tag_within_a_deck(cards: Path, tmp_path: Path) -> None:
    conn, deck = mixed_world(cards, tmp_path)
    # Spanish's many old cards no longer hold back the other decks, and its grammar and vocabulary alternate.
    assert shown_ids(conn, deck) == ["es-g1", "rome-a", "it-a", "es-v1", "rome-b", "es-g2", "es-v2"]
    # The last reviews count: after Spanish, Italian and Spanish again, History has waited longest, then Italian, then Spanish,
    # whose vocabulary went before its grammar.
    for card_id in ("es-v2", "it-a", "es-g2"):
        conn.execute(
            """INSERT INTO flashcard_reviews (card_id, reviewed_at, kind, rating, state_after, scheduler, version)
               VALUES (?, ?, 'review', 3, '{}', '', '')""", (card_id, flashcards.iso(NOW - timedelta(days=1))))
    assert shown_ids(conn, deck) == ["rome-a", "it-a", "es-v1", "rome-b", "es-g1", "es-v2", "es-g2"]


def test_a_deck_or_tag_set_to_less_often_gets_fewer_turns(cards: Path, tmp_path: Path) -> None:
    conn, deck = mixed_world(cards, tmp_path)
    for card_id in ("es-g2", "rome-b", "it-a"):
        conn.execute(
            """INSERT INTO flashcard_reviews (card_id, reviewed_at, kind, rating, state_after, scheduler, version)
               VALUES (?, ?, 'review', 3, '{}', '', '')""", (card_id, flashcards.iso(NOW - timedelta(days=1))))
    # One review of each deck last, Spanish's of its grammar: Spanish's vocabulary waits longest, so it goes first.
    assert shown_ids(conn, deck) == ["es-v1", "rome-a", "it-a", "es-g1", "rome-b", "es-v2", "es-g2"]

    def less(kind: str, name: str, on: bool, at: int) -> dict[str, list[str]]:
        return flashcards.save_less(conn, deck.cards(), flashcards_part.Less(kind=kind, name=name, less=on, at=at))

    assert less("deck", "spanish", True, 2000) == {"decks": ["spanish"], "tags": []}
    assert shown_ids(conn, deck) == ["rome-a", "it-a", "rome-b", "es-v1", "es-g1", "es-v2", "es-g2"]
    # An older press arriving late leaves the newer one in place.
    assert less("deck", "spanish", False, 1000) == {"decks": ["spanish"], "tags": []}
    assert less("deck", "spanish", False, 3000) == {"decks": [], "tags": []}
    # A tag holds the tags beneath it; Spanish's vocabulary keeps the deck's turns, and its grammar waits.
    assert less("tag", "lang::es::grammar", True, 3000) == {"decks": [], "tags": ["lang::es::grammar"]}
    assert shown_ids(conn, deck) == ["es-v1", "rome-a", "it-a", "es-v2", "rome-b", "es-g1", "es-g2"]
    assert less("tag", "lang::es", True, 3000)["tags"] == ["lang::es", "lang::es::grammar"]
    # With every Spanish card less often through its tag, the deck waits as a less often deck does.
    assert shown_ids(conn, deck) == ["rome-a", "it-a", "rome-b", "es-v1", "es-g1", "es-v2", "es-g2"]
    assert flashcards.card_list(conn, deck.cards(), NOW, ZONE, UNLIMITED)["less"] == {
        "decks": [], "tags": ["lang::es", "lang::es::grammar"]}


def test_new_cards_take_their_slots_mixed_and_the_cards_page_has_their_order(cards: Path, tmp_path: Path,
                                                                            monkeypatch) -> None:
    new = {"es-g1": ("spanish", "lang::es::grammar"), "es-g2": ("spanish", "lang::es::grammar"),
           "es-v1": ("spanish", "lang::es::vocab"), "it-a": ("italian", "lang::it::idiom"),
           "it-b": ("italian", "lang::it::idiom"), "es-late": ("spanish", "lang::es::vocab"),
           "rome-a": ("history", "history::dates")}
    for day, (card_id, (deck, tag)) in enumerate(new.items()):
        created = "2026-12-05T08:00:00Z" if card_id == "es-late" else f"2026-11-0{day + 1}T08:00:00Z"
        write_card(cards, card_id, deck=deck, created=created, tags=f"[{tag}]")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    deck = flashcards.Deck(cards)

    def new_order() -> list[str]:
        return flashcards.card_list(conn, deck.cards(), NOW, ZONE, UNLIMITED)["new_order"]

    # history takes no slot, and a card made after now waits.
    assert new_order() == ["es-g1", "it-a", "es-v1", "it-b", "es-g2"]
    flashcards.save_less(conn, deck.cards(), flashcards_part.Less(kind="deck", name="spanish", less=True, at=1000))
    # Spanish waits three turns, so Italian's two go first.
    assert new_order() == ["it-a", "it-b", "es-g1", "es-v1", "es-g2"]
    # A card started today keeps the slots after it where they were.
    rated = fsrs(1, NOW + timedelta(days=9), NOW - timedelta(minutes=5))
    flashcards._log(conn, "es-g1", flashcards.iso(NOW - timedelta(minutes=5)), "review", 1, (1, 1), None, rated,
                    "between_steps", 1, None)
    flashcards._save_state(conn, "es-g1", rated)
    assert new_order() == ["it-a", "it-b", "es-v1", "es-g2"]
    # Reviews take today's slots in the same order, and the next card waiting asks for more.
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 3)
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"]
    assert sorted(card["id"] for card in shown if "ask_more" not in card) == ["it-a", "it-b", "rome-a"]
    assert [card["id"] for card in shown if "ask_more" in card] == ["es-v1"]
    # Rating a later one of today's cards first leaves the others their slots.
    flashcards._log(conn, "it-b", flashcards.iso(NOW - timedelta(minutes=4)), "review", 1, (1, 1), None, rated,
                    "between_steps", 1, None)
    flashcards._save_state(conn, "it-b", rated)
    shown = flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["cards"]
    assert sorted(card["id"] for card in shown if "ask_more" not in card) == ["it-a", "rome-a"]
    assert [card["id"] for card in shown if "ask_more" in card] == ["es-v1"]


def test_a_less_often_tag_keeps_its_turns_review_after_review(cards: Path, tmp_path: Path) -> None:
    # With a short memory of reviews, a less often tag among many got no turn at all.
    groups = [("italian", "lang::it::idiom"), ("history", "history::dates")]
    groups += [("spanish", f"lang::es::{name}") for name in ("vocab", "idiom", "verb", "register", "grammar")]
    for deck, tag in groups:
        for n in range(45):
            path = cards / "cards" / deck / f"{tag.replace('::', '-')}-{n}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(card_text(path.stem, deck, confirmed="2026-11-02T08:00:00Z", tags=f"[{tag}]"),
                            encoding="utf-8")
    git(cards, "add", "-A")
    git(cards, "commit", "-q", "-m", "Add cards")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    known = flashcards.Deck(cards).cards()
    for card_id in known:
        conn.execute("INSERT INTO flashcard_states VALUES (?, ?, '', '')", (card_id, flashcards.json.dumps(
            fsrs(2, NOW - timedelta(minutes=1), NOW - timedelta(days=5)))))
    flashcards.save_less(conn, known, flashcards_part.Less(kind="tag", name="lang::es::grammar", less=True, at=1000))
    turns = {tag: 0 for _, tag in groups}
    for _ in range(120):
        card = known[flashcards.board(conn, known, NOW, ZONE, UNLIMITED)["cards"][0]["id"]]
        turns[card.tags[0]] += 1
        conn.execute(
            """INSERT INTO flashcard_reviews (card_id, reviewed_at, kind, rating, state_after, scheduler, version)
               VALUES (?, ?, 'review', 3, '{}', '', '')""", (card.id, flashcards.iso(NOW)))
        flashcards._save_state(conn, card.id, fsrs(2, NOW + timedelta(days=3), NOW))
    # The decks and Spanish's normal tags take even turns, and grammar fewer, but some.
    spanish = [turns[tag] for _, tag in groups[2:6]]
    assert max(spanish) - min(spanish) <= 1 and abs(turns["lang::it::idiom"] - turns["history::dates"]) <= 1, turns
    assert 2 <= turns["lang::es::grammar"] <= min(spanish) / 2, turns

def test_a_less_often_tag_leaves_its_deck_its_share(cards: Path, tmp_path: Path) -> None:
    groups = [("french", "lang::fr::idiom"), ("portuguese", "lang::pt::vocab"), ("portuguese", "lang::pt::grammar")]
    for deck, tag in groups:
        for n in range(60):
            path = cards / "cards" / deck / f"{tag.replace('::', '-')}-{n}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(card_text(path.stem, deck, confirmed="2026-11-02T08:00:00Z", tags=f"[{tag}]"),
                            encoding="utf-8")
    git(cards, "add", "-A")
    git(cards, "commit", "-q", "-m", "Add cards")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    known = flashcards.Deck(cards).cards()
    for card_id in known:
        conn.execute("INSERT INTO flashcard_states VALUES (?, ?, '', '')", (card_id, flashcards.json.dumps(
            fsrs(2, NOW - timedelta(minutes=1), NOW - timedelta(days=5)))))
    flashcards.save_less(conn, known, flashcards_part.Less(kind="tag", name="lang::pt::grammar", less=True, at=1000))
    turns = {tag: 0 for _, tag in groups}
    for _ in range(100):
        card = known[flashcards.board(conn, known, NOW, ZONE, UNLIMITED)["cards"][0]["id"]]
        turns[card.tags[0]] += 1
        conn.execute(
            """INSERT INTO flashcard_reviews (card_id, reviewed_at, kind, rating, state_after, scheduler, version)
               VALUES (?, ?, 'review', 3, '{}', '', '')""", (card.id, flashcards.iso(NOW)))
        flashcards._save_state(conn, card.id, fsrs(2, NOW + timedelta(days=3), NOW))
    # Portuguese keeps half the turns; its grammar's fewer turns go to its vocabulary, not to French.
    assert turns["lang::fr::idiom"] == 50, turns
    assert 3 * turns["lang::pt::grammar"] - 3 <= turns["lang::pt::vocab"] <= 3 * turns["lang::pt::grammar"] + 3, turns


def test_a_less_often_tag_takes_its_turns_among_many(cards: Path) -> None:
    def card(card_id: str, tag: str, minute: int) -> flashcards.Card:
        return flashcards.Card(id=card_id, deck="spanish", path="p", status="active",
                               created=NOW - timedelta(minutes=minute), confirmed=None, versions=(("Q", "A"),),
                               explanation="", tags=(tag,))
    # Ten other tags, and the slow tag's cards waiting longest.
    waiting = [card(f"slow-{n}", "lang::es::grammar", 100 + n) for n in range(4)]
    waiting += [card(f"t{tag}-{n}", f"lang::es::t{tag}", n) for tag in range(10) for n in range(6)]
    order = [card.id for card in flashcards.mix([(card.created, card) for card in waiting], [],
                                                 (set(), {"lang::es::grammar"}))]
    slow = [index for index, card_id in enumerate(order) if card_id.startswith("slow-")]
    # About one turn for every LESS_OFTEN of each other tag's, though its cards wait longest, and all once the others run out.
    assert slow == [30, 61, 62, 63]


def test_less_often_refuses_an_unknown_deck_or_tag(fc_world: World, cards: Path) -> None:
    write_card(cards, "es", deck="spanish", tags="[lang::es::grammar]")

    def put(body: dict, status: int) -> object:
        response = fc_world.client.put("/api/flashcards/less", json=body | {"at": 1000}, headers=fc_world.user())
        assert response.status_code == status, response.text
        return response.json()

    put({"kind": "deck", "name": "latin", "less": True}, 404)
    put({"kind": "tag", "name": "lang::e", "less": True}, 404)
    put({"kind": "folder", "name": "spanish", "less": True}, 400)
    assert put({"kind": "tag", "name": "lang", "less": True}, 200) == {"decks": [], "tags": ["lang"]}
    assert put({"kind": "deck", "name": "spanish", "less": True}, 200) == {"decks": ["spanish"], "tags": ["lang"]}


def test_status_pauses_resumes_drops_and_brings_back_a_card(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    path = cards / "cards/history/fresh.md"
    steps = [("active", "suspended", "Pause"), ("suspended", "active", "Resume"), ("active", "dropped", "Drop"),
             ("dropped", "active", "Bring back"), ("active", "suspended", "Pause"), ("suspended", "dropped", "Drop")]
    for was, status, words in steps:
        assert post(fc_world, "status", {"card_id": "fresh", "was": was, "status": status}) == {"ok": True}
        assert flashcards.parse(cards, path).status == status
        assert git(cards, "log", "-1", "--format=%s") == f"{words} fresh on the Cards page in Cockpit\n"
    conn = db.connect(fc_world.db_path)
    try:
        kinds = [row[0] for row in conn.execute("SELECT kind FROM flashcard_reviews WHERE card_id = 'fresh' ORDER BY id")]
    finally:
        conn.close()
    assert kinds == ["drop", "undrop", "drop"]
    # A change made since on another page is kept: the card is dropped now, not paused.
    post(fc_world, "status", {"card_id": "fresh", "was": "suspended", "status": "active"}, 409)
    post(fc_world, "status", {"card_id": "fresh", "was": "dropped", "status": "dropped"}, 400)
    post(fc_world, "status", {"card_id": "missing", "was": "active", "status": "dropped"}, 404)
    post(fc_world, "status", {"card_id": "fresh", "was": "dropped", "status": "draft"}, 400)
    assert flashcards.parse(cards, path).status == "dropped"


def test_cards_lists_every_card_past_its_draft_with_its_snoozes(fc_world: World, cards: Path) -> None:
    write_card(cards, "older", created="2026-11-01T10:00:00Z", front="What was the **Senate**?", why="Pairs.",
               tags="[history::rome::empire]")
    write_card(cards, "draft", status="draft")
    write_card(cards, "paused", status="suspended", confirmed="2026-12-02T08:00:00Z")
    write_card(cards, "es", deck="spanish", status="dropped")
    week = flashcards.iso(datetime.now(UTC) + timedelta(days=7))
    post(fc_world, "snooze", {"card_id": "older", "until": week, "ends": None})
    post(fc_world, "snooze-deck", {"deck": "spanish", "until": week, "ends": None})
    post(fc_world, "snooze-tag", {"tag": "history::rome", "until": week, "ends": None})
    response = fc_world.client.get("/api/flashcards/cards", headers=fc_world.user())
    assert response.status_code == 200, response.text
    listed = response.json()
    assert [(card["id"], card["deck"], card["status"], card["new"]) for card in listed["cards"]] == [
        ("older", "history", "active", True), ("es", "spanish", "dropped", True),
        ("paused", "history", "suspended", False)]
    older = listed["cards"][0]
    assert (older["front"], older["back"], older["explanation"]) == (
        "<p>What was the <strong>Senate</strong>?</p>\n", "<p>Romulus.</p>\n", "<p>Pairs.</p>\n")
    assert (older["tags"], older["snoozed_until"], older["state"]) == (["history::rome::empire"], week, None)
    assert listed["less"] == {"decks": [], "tags": []}
    assert (listed["deck_snoozes"], listed["tag_snoozes"]) == ({"spanish": week}, {"history::rome": week})
    assert len(listed["day_ends"]) == 7 and listed["new_per_day"] == flashcards.NEW_PER_DAY


def test_the_cards_page_is_served_framed(fc_world: World) -> None:
    response = fc_world.client.get("/cards")
    assert response.status_code == 200
    assert "frame-ancestors 'self'" in response.headers["content-security-policy"]
    assert "/static/cards.js?v=" in response.text


def test_board_day_ends_follow_cockpits_review_day_across_daylight_saving(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "cockpit.db")
    try:
        db.migrate(conn)
        flashcards.create_tables(conn)
        before = datetime(2026, 3, 28, 2, 59, tzinfo=UTC)
        after = before + timedelta(minutes=1)
        assert flashcards.board(conn, {}, before, ZONE, UNLIMITED)["day_ends"] == [
            "2026-03-28T03:00:00.000Z",
            *[f"2026-03-{day:02d}T02:00:00.000Z" for day in range(29, 32)],
            *[f"2026-04-{day:02d}T02:00:00.000Z" for day in range(1, 4)],
        ]
        assert flashcards.board(conn, {}, after, ZONE, UNLIMITED)["day_ends"][0] == "2026-03-29T02:00:00.000Z"
    finally:
        conn.close()


def test_new_cards_from_limited_decks_show_a_few_a_day(cards: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 2)
    for n in range(4):
        write_card(cards, f"es-{n}", deck="spanish", created=f"2026-12-0{n + 1}T10:00:00Z")
    write_card(cards, "es-future", deck="spanish", created="2026-12-04T10:00:00Z")
    write_card(cards, "rome-a", created="2026-12-02T10:00:00Z")
    write_card(cards, "rome-b", created="2026-12-02T11:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    deck = flashcards.Deck(cards)

    def shown_at(at: datetime) -> list[str]:
        # The card asking how many more new cards to take today is not one of the day's own.
        return sorted(card["id"] for card in flashcards.board(conn, deck.cards(), at, ZONE, UNLIMITED)["cards"] if "ask_more" not in card)

    def shown() -> list[str]:
        return shown_at(NOW)

    # The oldest new Spanish cards up to the limit; the history cards all show; the next Spanish card asks, outside the due count.
    assert shown() == ["es-0", "es-1", "rome-a", "rome-b"]
    assert flashcards.board(conn, deck.cards(), NOW, ZONE, UNLIMITED)["due"] == 4

    def first_rating(card_id: str, at: datetime) -> None:
        flashcards._log(conn, card_id, flashcards.iso(at), "review", 1, (1, 1), None, fsrs(1, NOW + timedelta(days=9), at),
                        "between_steps", 1, None)
        flashcards._save_state(conn, card_id, fsrs(1, NOW + timedelta(days=9), at))

    # NOW is 13:00 in Amsterdam, so today began at 04:00 there, 03:00 UTC. A first rating just before counts for the
    # day before; history ratings never count.
    first_rating("es-0", datetime(2026, 12, 3, 2, 59, tzinfo=UTC))
    first_rating("rome-a", datetime(2026, 12, 3, 9, 0, tzinfo=UTC))
    assert shown() == ["es-1", "es-2", "rome-b"]
    first_rating("es-1", datetime(2026, 12, 3, 3, 0, tzinfo=UTC))
    assert shown() == ["es-2", "rome-b"]
    # A later rating of a card started today counts once.
    flashcards._log(conn, "es-1", flashcards.iso(NOW), "review", 3, (1, 1), fsrs(1, NOW, NOW), fsrs(2, NOW, NOW),
                    "between_steps", 1, None)
    assert shown() == ["es-2", "rome-b"]
    first_rating("es-2", NOW)
    assert shown() == ["rome-b"]
    # The limit starts over at 04:00 the next day.
    assert shown_at(datetime(2026, 12, 4, 2, 59, tzinfo=UTC)) == ["rome-b"]
    assert shown_at(datetime(2026, 12, 4, 12, 0, tzinfo=UTC)) == ["es-3", "es-future", "rome-b"]
    # A rating stamped just after 04:00, on a clock running ahead, counts for the new day only.
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 4)
    first_rating("es-3", datetime(2026, 12, 4, 3, 0, 15, tzinfo=UTC))
    for at, left in ((datetime(2026, 12, 4, 2, 59, 45, tzinfo=UTC), 2), (datetime(2026, 12, 4, 3, 0, 30, tzinfo=UTC), 3)):
        assert flashcards._new_left(flashcards._started_today(conn, deck.cards(), at, ZONE, UNLIMITED), 4) == left


def test_cards_of_unlimited_decks_skip_the_new_card_limit(cards: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 0)
    write_card(cards, "es-a", deck="spanish", created="2026-12-01T10:00:00Z")
    write_card(cards, "review-pin", deck="notes", created="2026-12-02T10:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    try:
        shown = flashcards.board(conn, flashcards.Deck(cards).cards(), NOW, ZONE, UNLIMITED)
        # The Spanish card only carries the question of how many more new cards to take today.
        assert [card["id"] for card in shown["cards"]] == ["review-pin", "es-a"]
        assert shown["cards"][1]["ask_more"] is not None
        assert shown["due"] == 1
    finally:
        conn.close()


def test_rating_a_new_card_uses_up_the_day_s_limit(fc_world: World, cards: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    write_card(cards, "it-a", deck="italian", created="2026-12-01T10:00:00Z")
    write_card(cards, "it-b", deck="italian", created="2026-12-02T10:00:00Z")
    assert [(card["id"], "ask_more" in card) for card in board(fc_world)["cards"]] == [("it-a", False), ("it-b", True)]
    post(fc_world, "review", review_body("it-a"))
    assert [(card["id"], "ask_more" in card) for card in board(fc_world)["cards"]] == [("it-b", True)]


def test_once_the_day_s_new_cards_are_done_the_next_asks_how_many_more(fc_world: World, cards: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    for n in range(4):
        write_card(cards, f"fr-{n}", deck="french", created=f"2026-12-0{n + 1}T10:00:00Z")
    write_card(cards, "rome-a")
    shown = board(fc_world)
    # Today's one new card, the unlimited deck's, then the next new card, asking.
    assert [card["id"] for card in shown["cards"]] == ["fr-0", "rome-a", "fr-1"]
    assert [card.get("ask_more") is not None for card in shown["cards"]] == [False, False, True]
    # The question is no card to review, so the due count leaves it out.
    assert shown["due"] == 2
    ask = shown["cards"][2]["ask_more"]
    assert (ask["today"], ask["waiting"]) == (1, 3)
    put = lambda body, status=200: fc_world.client.post("/api/flashcards/new-today", json=body, headers=fc_world.user())

    # Two more today: both show as plain new cards, and the next waiting one asks again.
    assert put({"day": ask["day"], "more": 2, "enough": False}).json() == {"day": ask["day"], "today": 3, "enough": False}
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["fr-0", "rome-a", "fr-1", "fr-2", "fr-3"]
    assert [card.get("ask_more") is not None for card in shown["cards"]] == [False] * 4 + [True]
    assert shown["cards"][4]["ask_more"] == {"day": ask["day"], "today": 3, "waiting": 1}
    # Enough for today: no card asks, and today's new cards stay.
    put({"day": ask["day"], "more": 0, "enough": True})
    assert [card["id"] for card in board(fc_world)["cards"]] == ["fr-0", "rome-a", "fr-1", "fr-2"]
    # A choice for a day that is over changes nothing.
    response = put({"day": "2026-12-01T03:00:00Z", "more": 9, "enough": False})
    assert response.status_code == 400 and "over" in response.text
    assert [card["id"] for card in board(fc_world)["cards"]] == ["fr-0", "rome-a", "fr-1", "fr-2"]


def test_taking_more_on_a_page_that_shows_an_older_count_adds_to_the_count(fc_world: World, cards: Path,
                                                                           monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    for n in range(2):
        write_card(cards, f"it-{n}", deck="italian", created=f"2026-12-0{n + 1}T10:00:00Z")
    ask = board(fc_world)["cards"][-1]["ask_more"]
    assert ask["today"] == 1
    put = lambda more: fc_world.client.post("/api/flashcards/new-today", json={"day": ask["day"], "more": more,
                                            "enough": False}, headers=fc_world.user()).json()
    assert put(10)["today"] == 11
    # A second page, still showing 1, takes 5 more.
    assert put(5) == {"day": ask["day"], "today": 16, "enough": False}
    conn = db.connect(fc_world.db_path)
    try:
        assert db.kv_get(conn, flashcards.NEW_TODAY_KEY)["today"] == 16
    finally:
        conn.close()


def test_review_saves_state_logs_and_confirms_with_looks_good(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    shown = board(fc_world)
    assert shown["cards"][0]["id"] == "fresh" and shown["ready"] is True
    body = review_body("fresh", looks_good=True)
    assert post(fc_world, "review", body) == {"state": body["state_after"]}
    assert flashcards.parse(cards, cards / "cards/history/fresh.md").confirmed is not None
    assert "Confirm fresh in Cockpit" in git(cards, "log", "-1", "--format=%s")
    assert git(cards, "status", "--porcelain") == ""
    shown = board(fc_world)
    assert shown["cards"] == [] and shown["due"] == 0
    conn = db.connect(fc_world.db_path)
    try:
        row = conn.execute("SELECT * FROM flashcard_reviews").fetchone()
        assert (row["kind"], row["rating"], row["reveal_ms"], row["shown_in"], row["scheduler"]) == (
            "review", 3, 2000, "between_steps", "FSRS-7")
    finally:
        conn.close()
    # A second page that still had the card new is told it moved on.
    post(fc_world, "review", review_body("fresh"), status=409)


def test_review_saves_the_typed_answer(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    write_card(cards, "other")
    post(fc_world, "review", review_body("fresh", answer="Romulus,\nwith Remus."))
    post(fc_world, "review", review_body("other"))
    # A rating a page queued before the answer box existed is saved, with no answer.
    legacy = review_body("other", state_before=stored_state(fc_world, "other"))
    del legacy["answer"]
    post(fc_world, "review", legacy)
    conn = db.connect(fc_world.db_path)
    try:
        assert [tuple(row) for row in conn.execute("SELECT card_id, answer FROM flashcard_reviews ORDER BY id")] == [
            ("fresh", "Romulus,\nwith Remus."), ("other", None), ("other", None)]
    finally:
        conn.close()
    write_card(cards, "third")
    post(fc_world, "review", review_body("third", answer="x" * 4001), 400)
    post(fc_world, "review", review_body("third", answer=""), 400)
    versionless = review_body("third", answer="Twins.")
    del versionless["card_version"]
    post(fc_world, "review", versionless, 400)


def stored_state(world: World, card_id: str) -> dict:
    conn = db.connect(world.db_path)
    try:
        return flashcards._stored(conn)[card_id]
    finally:
        conn.close()


def answers(world: World, since: str, status: int = 200) -> list[dict]:
    response = world.client.get("/api/flashcards/answers", params={"since": since}, headers=world.agent())
    assert response.status_code == status, response.text
    return response.json()


def test_answers_lists_typed_answers_since_a_day_beside_the_card(fc_world: World, cards: Path, monkeypatch, capsys) -> None:
    write_card(cards, "founding", front="Who founded *Rome*?", back="Romulus.", why="Twins.",
               more="\n## Front 2\n\nWhy Romulus?\n\n## Back 2\n\nIt adapts.\n")
    gone = write_card(cards, "gone")
    conn = db.connect(fc_world.db_path)
    try:
        with db.transaction(conn):
            for card_id, at, version, answer in [
                ("founding", "2026-11-30T23:59:59.999Z", 1, "Too early."),
                ("founding", "2026-12-02T09:00:00.000Z", 2, "Raised by a wolf."),
                ("founding", "2026-12-01T00:00:00.000Z", 1, "Twins."),
                ("founding", "2026-12-01T08:00:00.000Z", 1, None),
                ("founding", "2026-12-03T08:00:00.000Z", 3, "A version since removed."),
                ("gone", "2026-12-04T08:00:00.000Z", 1, "Its file is gone."),
            ]:
                flashcards._log(conn, card_id, at, "review", 3, (1, 1), None, fsrs(2, NOW, NOW), "between_steps", version,
                                answer)
    finally:
        conn.close()
    gone.unlink()
    found = answers(fc_world, "2026-12-01")
    assert [entry["answer"] for entry in found] == [
        "Twins.", "Raised by a wolf.", "A version since removed.", "Its file is gone."]
    assert found[0] == {
        "id": 3, "shown_at": "2026-11-30T23:59:59.998Z", "reviewed_at": "2026-12-01T00:00:00.000Z", "card_id": "founding", "deck": "history",
        "path": "cards/history/founding.md", "rating": 3, "card_version": 1, "answer": "Twins.",
        "front": "Who founded *Rome*?", "back": "Romulus.", "explanation": "Twins.", "status": "active",
    }
    assert (found[1]["front"], found[1]["back"]) == ("Why Romulus?", "It adapts.")
    assert {key: found[2][key] for key in ("deck", "front", "back", "explanation", "status")} == {
        "deck": "history", "front": None, "back": None, "explanation": None, "status": "active"}
    assert {key: found[3][key] for key in ("deck", "path", "front", "back", "explanation", "status")} == dict.fromkeys(
        ("deck", "path", "front", "back", "explanation", "status"))
    assert answers(fc_world, "2026-12-05") == []
    answers(fc_world, "2026-12-32", 400)
    answers(fc_world, "last week", 400)
    route_cli_to(fc_world, monkeypatch)
    assert cli.main(["flashcards", "answers", "--since", "2026-12-01"]) == 0
    assert json.loads(capsys.readouterr().out) == found
    with pytest.raises(SystemExit):
        cli.main(["flashcards", "answers", "--since", "2026-12-32"])


def test_review_refuses_future_times_and_bad_states(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    post(fc_world, "review", review_body("fresh", reviewed_at=flashcards.iso(datetime.now(UTC) + timedelta(hours=1))), 400)
    post(fc_world, "review", review_body("fresh", state_after={"state": 9, "dueAt": "x"}), 400)
    post(fc_world, "review", review_body("missing"), 404)


def test_looks_good_waits_while_the_card_file_has_changes(fc_world: World, cards: Path) -> None:
    path = write_card(cards, "fresh")
    path.write_text(path.read_text() + "\nEdited.\n")
    post(fc_world, "review", review_body("fresh", looks_good=True), 409)
    # The refused commit undoes the rating too, so the card shows again as it was.
    assert board(fc_world)["cards"][0]["state"] is None
    conn = db.connect(fc_world.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM flashcard_reviews").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_failed_commit_undoes_the_rating_and_the_file(fc_world: World, cards: Path) -> None:
    path = write_card(cards, "fresh")
    before = path.read_text()
    hook = cards / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(RuntimeError, match="git commit"):
        fc_world.client.post("/api/flashcards/review", json=review_body("fresh", looks_good=True), headers=fc_world.user())
    assert path.read_text() == before and git(cards, "status", "--porcelain") == ""
    assert board(fc_world)["cards"][0]["state"] is None


def test_ask_for_a_change_messages_the_flashcards_session(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    item = put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    post(fc_world, "review", review_body("fresh", rating=2, comment="  Say when it matters most. "))
    conn = db.connect(fc_world.db_path)
    try:
        message = conn.execute("SELECT * FROM messages ORDER BY id DESC").fetchone()
    finally:
        conn.close()
    assert message["text"] == ("Flashcard change request for `fresh` (cards/history/fresh.md), rated Hard:\n\n"
                               "Say when it matters most.")
    assert message["item_id"] == item["id"]


def test_a_change_request_without_a_rating_leaves_the_schedule(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh", more="\n## Front 2\n\nSecond?\n\n## Back 2\n\nTwo.\n")
    item = put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    post(fc_world, "change", {"card_id": "fresh", "card_version": 2, "comment": "  Say when it matters most. "})
    conn = db.connect(fc_world.db_path)
    try:
        message = conn.execute("SELECT * FROM messages ORDER BY id DESC").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM flashcard_reviews").fetchone()[0] == 0
    finally:
        conn.close()
    assert message["text"] == ("Flashcard change request for `fresh` (cards/history/fresh.md), shown as version 2, "
                               "not rated:\n\nSay when it matters most.")
    assert message["item_id"] == item["id"]
    shown = board(fc_world)
    assert shown["cards"] == []
    assert [(held["id"], held["deck"], held["front"]) for held in shown["held"]] == [
        ("fresh", "history", "<p>Who founded <em>Rome</em>?</p>\n")]
    post(fc_world, "change", {"card_id": "fresh", "card_version": 1, "comment": "   "}, status=400)
    post(fc_world, "change", {"card_id": "gone", "card_version": 1, "comment": "Hm."}, status=404)


def test_a_card_sent_for_a_change_comes_back_after_short_term_cards_once_its_text_changes(fc_world: World,
                                                                                         cards: Path) -> None:
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    write_card(cards, "older", created="2026-11-01T10:00:00Z")
    write_card(cards, "fresh")
    post(fc_world, "change", {"card_id": "fresh", "card_version": 1, "comment": "Say when."})
    assert [card["id"] for card in board(fc_world)["cards"]] == ["older"]
    # Confirming or pausing it is no edit of its text: it keeps waiting.
    write_card(cards, "fresh", confirmed="2026-12-14T10:00:00Z")
    assert [card["id"] for card in board(fc_world)["cards"]] == ["older"]
    write_card(cards, "fresh", back="Romulus, in 753 BC.")
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]][:1] == ["fresh"] and shown["held"] == []
    # Its rating ends the wait for good.
    post(fc_world, "review", review_body("fresh"))
    write_card(cards, "fresh", back="Romulus.")
    assert "fresh" not in [card["id"] for card in board(fc_world)["cards"]]


def test_edited_cards_come_after_short_term_cards_and_a_brought_back_card_first(cards: Path, tmp_path: Path) -> None:
    for card_id in ("edited-plain", "short", "edited-short", "plain", "waiting"):
        write_card(cards, card_id, confirmed="2026-11-02T08:00:00Z")
    conn = db.connect(tmp_path / "cockpit.db")
    db.migrate(conn)
    flashcards.create_tables(conn)
    states = {"edited-plain": fsrs(2, NOW - timedelta(days=1), NOW - timedelta(days=4)),
              "short": fsrs(1, NOW - timedelta(minutes=1), NOW - timedelta(minutes=5)),
              "edited-short": fsrs(3, NOW - timedelta(minutes=2), NOW - timedelta(minutes=10)),
              "plain": fsrs(2, NOW - timedelta(days=2), NOW - timedelta(days=5)),
              "waiting": fsrs(2, NOW - timedelta(days=3), NOW - timedelta(days=6))}
    for card_id, state in states.items():
        conn.execute("INSERT INTO flashcard_states VALUES (?, ?, '', '')", (card_id, flashcards.json.dumps(state)))
    deck = flashcards.Deck(cards)
    known = deck.cards()
    holds = {"edited-plain": "older text", "edited-short": "older text", "waiting": flashcards._text(known["waiting"])}
    for card_id, text in holds.items():
        conn.execute("INSERT INTO flashcard_change_holds VALUES (?, ?, ?)", (card_id, text, "2026-12-03T11:00:00Z"))
    shown = flashcards.board(conn, known, NOW, ZONE, UNLIMITED)
    # The edited card still mid-session goes among the cards mid-session, by its due time.
    assert [card["id"] for card in shown["cards"]] == ["edited-short", "short", "edited-plain", "plain"]
    assert [card["id"] for card in shown["held"]] == ["waiting"]
    flashcards._wake_card(conn, "plain")
    shown = flashcards.board(conn, known, NOW, ZONE, UNLIMITED)
    assert [card["id"] for card in shown["cards"]] == ["plain", "edited-short", "short", "edited-plain"]
    assert [card["id"] for card in shown["held"]] == ["waiting"]


def test_a_card_waiting_for_its_change_comes_back_on_a_press_or_leaves_with_a_drop(fc_world: World, cards: Path) -> None:
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    write_card(cards, "fresh")
    write_card(cards, "other")
    post(fc_world, "change", {"card_id": "fresh", "card_version": 1, "comment": "Say when."})
    assert post(fc_world, "end-hold", {"card_id": "fresh"}) == {"ok": True}
    shown = board(fc_world)
    assert shown["cards"][0]["id"] == "fresh" and shown["held"] == []
    post(fc_world, "end-hold", {"card_id": "fresh"}, 409)
    post(fc_world, "change", {"card_id": "other", "card_version": 1, "comment": "Hm."})
    post(fc_world, "drop", {"card_id": "other", "dropped": True})
    post(fc_world, "drop", {"card_id": "other", "dropped": False})
    shown = board(fc_world)
    assert shown["held"] == [] and "other" in [card["id"] for card in shown["cards"]]


def test_a_new_card_brought_back_from_its_change_shows_past_the_day_s_limit(fc_world: World, cards: Path,
                                                                            monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    # Delivery moves the first request to a new session and refuses the second while it does; this test is on the cards.
    monkeypatch.setattr(fc_world.deliverer, "start", lambda *_: None)
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    write_card(cards, "it-a", deck="italian", created="2026-12-01T10:00:00Z")
    write_card(cards, "it-b", deck="italian", created="2026-12-02T10:00:00Z")
    write_card(cards, "it-c", deck="italian", created="2026-12-03T10:00:00Z")
    write_card(cards, "it-d", deck="italian", created="2026-12-04T10:00:00Z")
    post(fc_world, "change", {"card_id": "it-a", "card_version": 1, "comment": "Say when."})
    post(fc_world, "change", {"card_id": "it-d", "card_version": 1, "comment": "Say where."})
    post(fc_world, "review", review_body("it-b"))
    [asking] = board(fc_world)["cards"]
    assert asking["id"] == "it-c"
    post(fc_world, "new-today", {"day": asking["ask_more"]["day"], "more": 0, "enough": True})
    assert board(fc_world)["cards"] == []
    # An ordinary wake, as Undo of a Drop, keeps today's limit.
    post(fc_world, "drop", {"card_id": "it-c", "dropped": True})
    post(fc_world, "drop", {"card_id": "it-c", "dropped": False})
    assert board(fc_world)["cards"] == []
    post(fc_world, "end-hold", {"card_id": "it-a"})
    assert [(card["id"], "ask_more" in card) for card in board(fc_world)["cards"]] == [("it-a", False)]
    # A second card brought back joins the first instead of taking its place.
    post(fc_world, "end-hold", {"card_id": "it-d"})
    assert [(card["id"], "ask_more" in card) for card in board(fc_world)["cards"]] == [("it-d", False), ("it-a", False)]
    # Dropping a brought-back card on the Cards page ends its pass, so bringing it back there keeps today's limit.
    post(fc_world, "status", {"card_id": "it-a", "was": "active", "status": "dropped"})
    post(fc_world, "status", {"card_id": "it-a", "was": "dropped", "status": "active"})
    assert [card["id"] for card in board(fc_world)["cards"]] == ["it-d"]


def test_undo_brings_a_brought_back_card_back_past_the_day_s_limit(fc_world: World, cards: Path, monkeypatch) -> None:
    """Undo of a rating, a drop or a snooze returns the card as it left, its pass past the limit too."""
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    write_card(cards, "it-a", deck="italian", created="2026-12-01T10:00:00Z")
    write_card(cards, "it-b", deck="italian", created="2026-12-02T10:00:00Z")
    write_card(cards, "it-c", deck="italian", created="2026-12-03T10:00:00Z")
    post(fc_world, "change", {"card_id": "it-a", "card_version": 1, "comment": "Say when."})
    post(fc_world, "review", review_body("it-b"))
    [asking] = board(fc_world)["cards"]
    post(fc_world, "new-today", {"day": asking["ask_more"]["day"], "more": 0, "enough": True})
    post(fc_world, "end-hold", {"card_id": "it-a"})
    shown = [{"id": "it-a"}]
    rated = review_body("it-a")
    post(fc_world, "review", rated)
    assert board(fc_world)["cards"] == []
    post(fc_world, "undo-review", {"card_id": "it-a", "state_after": rated["state_after"], "looks_good": False})
    assert [{"id": card["id"]} for card in board(fc_world)["cards"]] == shown
    post(fc_world, "drop", {"card_id": "it-a", "dropped": True})
    post(fc_world, "drop", {"card_id": "it-a", "dropped": False})
    assert [{"id": card["id"]} for card in board(fc_world)["cards"]] == shown
    until = flashcards.iso(datetime.now(UTC) + timedelta(hours=2))
    post(fc_world, "snooze", {"card_id": "it-a", "until": until, "ends": None})
    post(fc_world, "snooze", {"card_id": "it-a", "until": None, "ends": until})
    assert [{"id": card["id"]} for card in board(fc_world)["cards"]] == shown
    # Bring back on the Cards page is a status change, which ends the pass.
    post(fc_world, "drop", {"card_id": "it-a", "dropped": True})
    post(fc_world, "status", {"card_id": "it-a", "was": "dropped", "status": "active"})
    assert board(fc_world)["cards"] == []


def test_the_ask_for_more_new_cards_leaves_out_a_brought_back_card(fc_world: World, cards: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    write_card(cards, "it-a", deck="italian", created="2026-12-01T10:00:00Z")
    write_card(cards, "it-b", deck="italian", created="2026-12-02T10:00:00Z")
    write_card(cards, "it-c", deck="italian", created="2026-12-03T10:00:00Z")
    post(fc_world, "change", {"card_id": "it-a", "card_version": 1, "comment": "Say when."})
    post(fc_world, "review", review_body("it-b"))
    post(fc_world, "end-hold", {"card_id": "it-a"})
    assert [(card["id"], card.get("ask_more", {}).get("waiting")) for card in board(fc_world)["cards"]] == [
        ("it-a", None), ("it-c", 1)]


def test_taking_more_after_rating_brought_back_cards_past_the_limit_shows_that_many_more(fc_world: World, cards: Path,
                                                                                        monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    put_item(fc_world, key=SESSION_KEY, title="Flashcards", sessions=["0b7a2c4e-1f3d-4e5a-9b6c-7d8e9f0a1b2c"])
    for name, day in (("it-a", 1), ("it-b", 2), ("it-c", 3), ("it-d", 4)):
        write_card(cards, name, deck="italian", created=f"2026-12-0{day}T10:00:00Z")
    post(fc_world, "change", {"card_id": "it-a", "card_version": 1, "comment": "Say when."})
    post(fc_world, "review", review_body("it-b"))
    post(fc_world, "end-hold", {"card_id": "it-a"})
    post(fc_world, "review", review_body("it-a"))
    # Two new cards rated against a limit of one.
    [asking] = board(fc_world)["cards"]
    assert (asking["id"], asking["ask_more"]["today"], asking["ask_more"]["waiting"]) == ("it-c", 1, 2)
    assert post(fc_world, "new-today", {"day": asking["ask_more"]["day"], "more": 1, "enough": False})["today"] == 3
    assert [(card["id"], "ask_more" in card) for card in board(fc_world)["cards"]] == [("it-c", False), ("it-d", True)]


def test_undo_takes_back_a_first_rating_and_its_looks_good(fc_world: World, cards: Path, monkeypatch) -> None:
    monkeypatch.setattr(flashcards, "NEW_PER_DAY", 1)
    # The Italian deck counts toward the new-card limit; history has none.
    path = write_card(cards, "fresh", deck="italian", more="\n## Front 2\n\nSecond?\n\n## Back 2\n\nTwo.\n")
    body = review_body("fresh", looks_good=True)
    post(fc_world, "review", body)
    assert board(fc_world)["cards"] == []
    # An older new card that comes in meanwhile, as when its snooze ends, waits behind the undone one.
    write_card(cards, "older", deck="italian", created="2026-11-01T10:00:00Z")
    assert post(fc_world, "undo-review", {"card_id": "fresh", "state_after": body["state_after"], "looks_good": True}) == {
        "ok": True}
    # The card is new again, unconfirmed, ready now, with its first version and today's new card back.
    assert "\nconfirmed:\n" in path.read_text()
    assert "Undo confirming fresh in Cockpit" in git(cards, "log", "-1", "--format=%s")
    shown = board(fc_world)
    assert shown["seed"] == [] and shown["ready"] is True
    # The older card asks how many more new cards to take today.
    assert [(card["id"], card["new"], card["state"], card["version"], "ask_more" in card) for card in shown["cards"]] == [
        ("fresh", True, None, 1, False), ("older", True, None, 1, True)]
    conn = db.connect(fc_world.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM flashcard_reviews").fetchone()[0] == 0
    finally:
        conn.close()
    post(fc_world, "undo-review", {"card_id": "fresh", "state_after": body["state_after"], "looks_good": True}, 409)


def test_undo_restores_the_schedule_and_leaves_a_later_rating(fc_world: World, cards: Path) -> None:
    path = write_card(cards, "fresh")
    first = fsrs(1, datetime.now(UTC) - timedelta(minutes=1), datetime.now(UTC))
    post(fc_world, "review", review_body("fresh", state_after=first))
    again = fsrs(1, datetime.now(UTC) - timedelta(seconds=30), datetime.now(UTC))
    # A confirmation given at a later rating goes with that rating.
    post(fc_world, "review", review_body("fresh", rating=1, looks_good=True, state_before=first, state_after=again))
    assert "\nconfirmed:\n" not in path.read_text()
    assert post(fc_world, "undo-review", {"card_id": "fresh", "state_after": again, "looks_good": True}) == {"ok": True}
    assert "\nconfirmed:\n" in path.read_text()
    assert board(fc_world)["cards"][0]["state"] == first
    # Another page rated the card after the rating this Undo is for, so its newest rating stays.
    good = fsrs(2, datetime.now(UTC) + timedelta(days=3), datetime.now(UTC))
    post(fc_world, "review", review_body("fresh", state_before=first, state_after=good))
    later_good = fsrs(2, datetime.now(UTC) + timedelta(days=9), datetime.now(UTC))
    post(fc_world, "review", review_body("fresh", state_before=good, state_after=later_good))
    post(fc_world, "undo-review", {"card_id": "fresh", "state_after": good, "looks_good": False}, 409)
    post(fc_world, "drop", {"card_id": "fresh", "dropped": True})
    post(fc_world, "undo-review", {"card_id": "fresh", "state_after": later_good, "looks_good": False}, 409)


def test_seed_records_the_confirmation_once(fc_world: World, cards: Path) -> None:
    write_card(cards, "known", confirmed="2026-12-02T08:00:00Z")
    shown = board(fc_world)
    assert shown["cards"] == [] and shown["seed"] == [{"id": "known", "confirmed": "2026-12-02T08:00:00.000Z"}]
    state = fsrs(2, NOW + timedelta(days=2), datetime(2026, 12, 2, 8, tzinfo=UTC))
    body = {"card_id": "known", "state_after": state, "reviewed_at": "2026-12-02T08:00:00.000Z"}
    post(fc_world, "seed", body | {"reviewed_at": "2026-12-02T09:00:00.000Z"}, 409)
    assert post(fc_world, "seed", body) == {"ok": True}
    # A second page recording it too is told it went through.
    assert post(fc_world, "seed", body) == {"ok": True}
    assert board(fc_world)["seed"] == []


def test_seed_matches_a_confirmation_with_microseconds(fc_world: World, cards: Path) -> None:
    write_card(cards, "known", confirmed="2026-12-02T08:00:00.123456Z")
    [entry] = board(fc_world)["seed"]
    state = fsrs(2, NOW + timedelta(days=2), datetime(2026, 12, 2, 8, tzinfo=UTC))
    assert post(fc_world, "seed", {"card_id": "known", "state_after": state, "reviewed_at": entry["confirmed"]}) == {"ok": True}


def test_drop_and_undo_edit_the_card_file(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    write_card(cards, "known", confirmed="2026-12-02T08:00:00Z")
    # Any active card can be dropped, a confirmed one as a new one.
    assert post(fc_world, "drop", {"card_id": "known", "dropped": True}) == {"ok": True}
    assert flashcards.parse(cards, cards / "cards/history/known.md").status == "dropped"
    assert "Drop known in Cockpit" in git(cards, "log", "-1", "--format=%s")
    post(fc_world, "drop", {"card_id": "known", "dropped": True}, 409)
    assert post(fc_world, "drop", {"card_id": "fresh", "dropped": True}) == {"ok": True}
    assert flashcards.parse(cards, cards / "cards/history/fresh.md").status == "dropped"
    assert board(fc_world)["cards"] == []
    post(fc_world, "drop", {"card_id": "fresh", "dropped": False})
    assert "Undo dropping fresh" in git(cards, "log", "-1", "--format=%s")
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["fresh"] and shown["ready"] is True


def test_snooze_keeps_one_card_out_until_its_time_and_undo_brings_it_back(fc_world: World, cards: Path) -> None:
    write_card(cards, "first", created="2026-11-01T10:00:00Z")
    write_card(cards, "second", created="2026-11-02T10:00:00Z")
    write_card(cards, "gone", status="dropped")
    soon = flashcards.iso(datetime.now(UTC) + timedelta(hours=2))
    assert post(fc_world, "snooze", {"card_id": "first", "until": soon, "ends": None}) == {"read_id": None}
    shown = board(fc_world)
    # The next card waits for the pace, as after a rating.
    assert [card["id"] for card in shown["cards"]] == ["second"] and shown["ready"] is False
    # Waiting lists the snoozed card, with when it comes back.
    assert shown["snoozed"] == [{"id": "first", "deck": "history", "front": "<p>Who founded <em>Rome</em>?</p>\n",
                                 "until": soon, "reading": False}]
    post(fc_world, "snooze", {"card_id": "gone", "until": soon, "ends": None}, 409)
    post(fc_world, "snooze", {"card_id": "second", "until": None, "ends": soon}, 409)
    post(fc_world, "snooze", {"card_id": "second", "until": "soon", "ends": None}, 400)
    post(fc_world, "snooze", {"card_id": "first", "until": None, "ends": soon})
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["first", "second"] and shown["ready"] is True
    assert shown["snoozed"] == []
    # A snooze whose time has passed, such as one sent offline, keeps nothing out and leaves the pace alone.
    late = flashcards.iso(datetime.now(UTC) - timedelta(minutes=1))
    response = post(fc_world, "snooze", {"card_id": "first", "until": late, "ends": None}, 409)
    assert f"ended at {late} before it reached Cockpit" in response["detail"]
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["first", "second"] and shown["ready"] is True
    # Nor does it end a later snooze, as one made on another device meanwhile.
    post(fc_world, "snooze", {"card_id": "first", "until": soon, "ends": None})
    post(fc_world, "snooze", {"card_id": "first", "until": late, "ends": None}, 409)
    assert [card["id"] for card in board(fc_world)["cards"]] == ["second"]
    # A snoozed card dropped meanwhile leaves Waiting.
    post(fc_world, "drop", {"card_id": "first", "dropped": True})
    assert board(fc_world)["snoozed"] == []


def test_a_snoozed_card_stays_out_mid_session(fc_world: World, cards: Path) -> None:
    write_card(cards, "learning")
    now = datetime.now(UTC)
    post(fc_world, "review", review_body("learning", state_after=fsrs(1, now - timedelta(minutes=1), now)))
    assert [card["id"] for card in board(fc_world)["cards"]] == ["learning"]
    post(fc_world, "snooze", {"card_id": "learning", "until": flashcards.iso(now + timedelta(hours=2)), "ends": None})
    assert board(fc_world)["cards"] == []


@pytest.mark.parametrize(("path", "target", "listed"), [
    ("snooze", {"card_id": "first"}, "snoozed"),
    ("snooze-deck", {"deck": "history"}, "snoozed_decks"),
    ("snooze-tag", {"tag": "history::greece"}, "snoozed_tags"),
])
def test_undo_only_ends_the_snooze_it_names(fc_world: World, cards: Path, path: str, target: dict, listed: str) -> None:
    write_card(cards, "first", tags="[history::greece]")
    write_card(cards, "second", "spanish", tags="[history::greece::athens]")
    now = datetime.now(UTC)
    old, new = [flashcards.iso(now + timedelta(hours=hours)) for hours in (1, 2)]
    post(fc_world, path, target | {"until": new}, 400)
    post(fc_world, path, target | {"until": None, "ends": None}, 400)
    post(fc_world, path, target | {"until": new, "ends": old}, 400)
    post(fc_world, path, target | {"until": old, "ends": None})
    post(fc_world, path, target | {"until": new, "ends": None})
    response = post(fc_world, path, target | {"until": None, "ends": old}, 409)
    assert f"no longer snoozed until {old}" in response["detail"]
    shown = board(fc_world)
    assert [row["until"] for row in shown[listed]] == [new]
    assert shown["ready"] is False
    equivalent = datetime.fromisoformat(new).astimezone(ZONE).isoformat()
    post(fc_world, path, target | {"until": None, "ends": equivalent})
    assert board(fc_world)[listed] == []
    assert board(fc_world)["ready"] is True


def test_snooze_rejects_a_time_that_overflows_utc(fc_world: World, cards: Path) -> None:
    write_card(cards, "first")
    response = post(fc_world, "snooze", {"card_id": "first", "until": "9999-12-31T23:00:00-05:00", "ends": None}, 400)
    assert "until is not a time" in response["detail"]


def test_snooze_deck_keeps_its_cards_out_until_its_time_and_undo_brings_them_back(fc_world: World, cards: Path) -> None:
    write_card(cards, "founding", created="2026-11-01T10:00:00Z")
    write_card(cards, "empire", created="2026-11-02T10:00:00Z")
    write_card(cards, "pero", "spanish")
    now = datetime.now(UTC)
    post(fc_world, "review", review_body("empire", state_after=fsrs(1, now - timedelta(minutes=1), now)))
    week = flashcards.iso(now + timedelta(days=7))
    assert post(fc_world, "snooze-deck", {"deck": "history", "until": week, "ends": None}) == {"ok": True}
    shown = board(fc_world)
    # Every card of the deck stays out, also one mid-session; the next card waits for the pace.
    assert [card["id"] for card in shown["cards"]] == ["pero"] and shown["ready"] is False
    assert shown["snoozed_decks"] == [{"deck": "history", "until": week}]
    post(fc_world, "snooze-deck", {"deck": "french", "until": week, "ends": None}, 404)
    post(fc_world, "snooze-deck", {"deck": "spanish", "until": None, "ends": week}, 409)
    post(fc_world, "snooze-deck", {"deck": "spanish", "until": "soon", "ends": None}, 400)
    post(fc_world, "snooze-deck", {"deck": "history", "until": None, "ends": week})
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["empire", "pero", "founding"] and shown["ready"] is True
    assert shown["snoozed_decks"] == []
    # A snooze whose time has passed, such as one sent offline, does not end a later one.
    post(fc_world, "snooze-deck", {"deck": "spanish", "until": week, "ends": None})
    late = flashcards.iso(now - timedelta(minutes=1))
    response = post(fc_world, "snooze-deck", {"deck": "spanish", "until": late, "ends": None}, 409)
    assert f"ended at {late} before it reached Cockpit" in response["detail"]
    assert [card["id"] for card in board(fc_world)["cards"]] == ["empire", "founding"]


def test_board_lists_only_active_deck_snoozes_in_end_time_order(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "cockpit.db")
    try:
        db.migrate(conn)
        flashcards.create_tables(conn)
        ended, soon, later = [flashcards.iso(NOW + timedelta(days=days)) for days in (-1, 1, 2)]
        conn.executemany("INSERT INTO flashcard_deck_snoozes (deck, until, snoozed_at) VALUES (?, ?, ?)",
                         [(deck, until, ended) for deck, until in (("spanish", later), ("french", ended), ("italian", soon))])
        assert flashcards.board(conn, {}, NOW, ZONE, UNLIMITED)["snoozed_decks"] == [
            {"deck": "italian", "until": soon}, {"deck": "spanish", "until": later},
        ]
    finally:
        conn.close()


@pytest.mark.parametrize("action", ["snooze", "drop", "undo-review"])
def test_waking_undropping_or_unrating_a_card_puts_it_ahead_of_a_full_board(fc_world: World, cards: Path, action: str) -> None:
    write_card(cards, "rome", created="2026-12-05T10:00:00Z")
    for i in range(flashcards.AHEAD):
        write_card(cards, f"rome-{i}")
    assert len(board(fc_world)["cards"]) == flashcards.AHEAD
    assert "rome" not in [card["id"] for card in board(fc_world)["cards"]]
    until = flashcards.iso(datetime.now(UTC) + timedelta(hours=1))
    if action == "snooze":
        post(fc_world, "snooze", {"card_id": "rome", "until": until, "ends": None})
        post(fc_world, "snooze", {"card_id": "rome", "until": None, "ends": until})
    elif action == "drop":
        post(fc_world, "drop", {"card_id": "rome", "dropped": True})
        post(fc_world, "drop", {"card_id": "rome", "dropped": False})
    else:
        body = review_body("rome")
        post(fc_world, "review", body)
        post(fc_world, "undo-review", {"card_id": "rome", "state_after": body["state_after"], "looks_good": False})
    shown = board(fc_world)
    assert shown["cards"][0]["id"] == "rome" and shown["ready"] is True
    now = datetime.now(UTC)
    post(fc_world, "review", review_body("rome", state_after=fsrs(2, now - timedelta(minutes=1), now)))
    assert "rome" not in [card["id"] for card in board(fc_world)["cards"]]


def test_snooze_tag_keeps_the_tag_and_those_beneath_it_out(fc_world: World, cards: Path) -> None:
    write_card(cards, "empire", created="2026-11-01T10:00:00Z", tags="[history::rome::empire, needs::text]")
    write_card(cards, "forum", created="2026-11-02T10:00:00Z", tags="[history::rome]")
    write_card(cards, "dacia", created="2026-11-03T10:00:00Z", tags="[history::romania]")
    week = flashcards.iso(datetime.now(UTC) + timedelta(days=7))
    assert post(fc_world, "snooze-tag", {"tag": "history::rome", "until": week, "ends": None}) == {"ok": True}
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["dacia"] and shown["ready"] is False
    assert shown["snoozed_tags"] == [{"tag": "history::rome", "until": week}]
    post(fc_world, "snooze-tag", {"tag": "history::egypt", "until": week, "ends": None}, 404)
    post(fc_world, "snooze-tag", {"tag": "history::romania", "until": None, "ends": week}, 409)
    post(fc_world, "snooze-tag", {"tag": "history::romania", "until": "soon", "ends": None}, 400)
    post(fc_world, "snooze-tag", {"tag": "history::rome", "until": None, "ends": week})
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["empire", "forum", "dacia"] and shown["ready"] is True
    assert shown["cards"][0]["tags"] == ["history::rome::empire", "needs::text"] and shown["snoozed_tags"] == []


def test_no_mic_rests_the_cards_that_need_one_and_marks_the_card_it_was_pressed_on(fc_world: World, cards: Path) -> None:
    write_card(cards, "spoken", created="2026-11-01T10:00:00Z", tags="[history::rome, needs::text]")
    write_card(cards, "dictation", created="2026-11-02T10:00:00Z", tags="[needs::audio-in]")
    write_card(cards, "rome", created="2026-11-03T10:00:00Z", tags="[needs::text]")
    until = flashcards.iso(datetime.now(UTC) + timedelta(hours=3))
    path = next(cards.rglob("spoken.md"))
    assert post(fc_world, "no-mic", {"card_id": "spoken", "until": until, "needs_mic": True}) == {"ok": True}
    assert "tags: [history::rome, needs::text, needs::audio-in]" in path.read_text() and git(cards, "status", "--porcelain") == ""
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["rome"] and shown["snoozed_tags"] == []
    state = fc_world.client.get("/api/state", headers=fc_world.user()).json()
    assert state["no_mic"]["until"] == until
    # Undo ends the hold and takes the mark off again, and the card that had it keeps it.
    post(fc_world, "no-mic", {"card_id": "spoken", "until": None, "needs_mic": False})
    assert "tags: [history::rome, needs::text]" in path.read_text()
    assert [card["id"] for card in board(fc_world)["cards"]] == ["spoken", "dictation", "rome"]
    post(fc_world, "no-mic", {"card_id": "nobody", "until": until, "needs_mic": True}, 404)
    assert fc_world.client.get("/api/state", headers=fc_world.user()).json()["no_mic"] is None


def test_no_mic_marks_a_card_whose_file_has_no_tags_line(fc_world: World, cards: Path) -> None:
    path = write_card(cards, "spoken")
    path.write_text(path.read_text().replace("tags: []\n", ""))
    git(cards, "commit", "-q", "-am", "Leave out the optional tags")
    until = flashcards.iso(datetime.now(UTC) + timedelta(hours=3))
    post(fc_world, "no-mic", {"card_id": "spoken", "until": until, "needs_mic": True})
    assert "related: []\ntags: [needs::audio-in]\n---\n" in path.read_text() and git(cards, "status", "--porcelain") == ""
    assert board(fc_world)["cards"] == []
    post(fc_world, "no-mic", {"card_id": "spoken", "until": None, "needs_mic": False})
    assert [(card["id"], card["tags"]) for card in board(fc_world)["cards"]] == [("spoken", [])]


def test_a_typed_time_moves_the_snooze_once_read(fc_world: World, cards: Path, monkeypatch) -> None:
    write_card(cards, "first")
    stand_in = flashcards.iso(datetime.now(UTC) + timedelta(minutes=30))
    read_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    monkeypatch.setattr(snooze_words, "read", lambda text, zone, now, events: read_at)
    words = {"text": "the day after tomorrow", "tz": "Europe/Amsterdam"}
    read_id = post(fc_world, "snooze", {"card_id": "first", "until": stand_in, "ends": None, "words": words})["read_id"]
    shown = board(fc_world)
    assert read_id and shown["snooze_reads"]["first"]["id"] == read_id
    assert shown["snoozed"][0]["until"] == flashcards.iso(read_at) and shown["snoozed"][0]["reading"] is False
    entry = shown["snooze_reads"]["first"]
    assert (entry["status"], entry["words"], entry["until"]) == ("read", "the day after tomorrow", flashcards.iso(read_at))
    post(fc_world, "snooze", {"card_id": "first", "until": None, "ends": stand_in, "words": words}, 400)
    post(fc_world, "snooze", {"card_id": "first", "until": stand_in, "ends": None, "read_id": read_id}, 400)
    # A page that still shows the stand-in wakes the card by naming the read; a stale read id only matches `ends`.
    post(fc_world, "snooze", {"card_id": "first", "until": None, "ends": stand_in, "read_id": "0" * 16}, 409)
    assert board(fc_world)["snoozed"][0]["until"] == flashcards.iso(read_at)
    post(fc_world, "snooze", {"card_id": "first", "until": None, "ends": stand_in, "read_id": read_id})
    shown = board(fc_world)
    assert shown["snoozed"] == [] and shown["snooze_reads"] == {}

    def unread(text, zone, now, events):
        raise snooze_words.Unread("no time in that")

    monkeypatch.setattr(snooze_words, "read", unread)
    post(fc_world, "snooze", {"card_id": "first", "until": stand_in, "ends": None, "words": {"text": "soonish", "tz": "UTC"}})
    shown = board(fc_world)
    assert [card["id"] for card in shown["cards"]] == ["first"] and shown["snoozed"] == []
    assert (shown["snooze_reads"]["first"]["status"], shown["snooze_reads"]["first"]["reason"]) == (
        "unread", "no time in that")
    # A plain snooze forgets the card's read.
    post(fc_world, "snooze", {"card_id": "first", "until": stand_in, "ends": None})
    assert board(fc_world)["snooze_reads"] == {}


def test_a_read_the_user_overtook_or_a_restart_cut_changes_nothing_or_wakes(fc_world: World, cards: Path) -> None:
    write_card(cards, "first")
    deck = flashcards.Deck(cards)
    stand_in = flashcards.iso(datetime.now(UTC) + timedelta(minutes=30))
    words = flashcards_part.SnoozeWords(text="tonight", tz="UTC")
    conn = db.connect(fc_world.db_path)
    try:
        read_id = flashcards.snooze(conn, deck, flashcards_part.Snooze(card_id="first", until=stand_in, ends=None, words=words))
        assert read_id is not None
        assert board(fc_world)["snoozed"][0]["reading"] is True
        # The user snoozed it again meanwhile: that snooze stands.
        later_until = flashcards.iso(datetime.now(UTC) + timedelta(days=3))
        flashcards.snooze(conn, deck, flashcards_part.Snooze(card_id="first", until=later_until, ends=None))
        flashcards.settle_read(conn, "first", read_id, datetime.now(UTC) + timedelta(hours=5), "")
        assert board(fc_world)["snoozed"][0]["until"] == later_until
        # A restart while reading wakes the card, with the reason.
        flashcards.snooze(conn, deck, flashcards_part.Snooze(card_id="first", until=stand_in, ends=None, words=words))
        assert flashcards.cut_reads(conn) == 1
        shown = board(fc_world)
        assert shown["snoozed"] == [] and shown["snooze_reads"]["first"]["reason"] == flashcards.READ_CUT
    finally:
        conn.close()


def test_settings_change_pace_and_pause(fc_world: World, cards: Path) -> None:
    write_card(cards, "fresh")
    until = flashcards.iso(datetime.now(UTC) + timedelta(minutes=30))
    response = fc_world.client.put("/api/flashcards/settings", json={"shift": -1, "paused_until": until, "back_to_back": False},
                                   headers=fc_world.user())
    assert response.json() == {"shift": -1, "paused_until": until, "back_to_back": False}
    shown = board(fc_world)
    assert (shown["pace"], shown["paused_until"], shown["ready"]) == (5, until, False)
    response = fc_world.client.put("/api/flashcards/settings", json={"shift": 0, "paused_until": "soon", "back_to_back": False},
                                   headers=fc_world.user())
    assert response.status_code == 400


def test_pace_counts_finished_steps_since_the_last_rating(fc_world: World, cards: Path) -> None:
    write_card(cards, "first", created="2026-11-01T10:00:00Z")
    write_card(cards, "second", created="2026-11-02T10:00:00Z")
    post(fc_world, "review", review_body("first"))
    assert (board(fc_world)["ready"], board(fc_world)["steps"]) == (False, 0)
    finish_steps(fc_world, 1000, 2)
    assert (board(fc_world)["ready"], board(fc_world)["steps"]) == (False, 2)
    finish_steps(fc_world, 1002, 1)
    assert (board(fc_world)["ready"], board(fc_world)["steps"]) == (True, 3)


def test_waking_a_snoozed_step_does_not_count_toward_the_pace(fc_world: World, cards: Path) -> None:
    write_card(cards, "first", created="2026-11-01T10:00:00Z")
    write_card(cards, "second", created="2026-11-02T10:00:00Z")
    post(fc_world, "review", review_body("first"))
    finish_steps(fc_world, 1000, 2)
    conn = db.connect(fc_world.db_path)
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO events (at, actor, kind, step_id, data) VALUES (?, 'user', 'step.snooze', ?, ?)",
                         (later(), 1002, '{"until": null}'))
    finally:
        conn.close()
    assert board(fc_world)["ready"] is False
    conn = db.connect(fc_world.db_path)
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO events (at, actor, kind, step_id, data) VALUES (?, 'user', 'step.snooze', ?, ?)",
                         (later(), 1003, '{"until": "2026-12-09T09:00:00Z", "aside": true}'))
    finally:
        conn.close()
    assert board(fc_world)["ready"] is True


FLASHCARD_FILES = ("flashcards.css", "flashcards.js", "flashcards-first.js", "fsrs.js", "cards.css", "cards.js")


def test_without_a_flashcards_table_cockpit_has_no_flashcards(world: World, tmp_path: Path, caplog) -> None:
    """A setup with no [flashcards] table: no part, routes, tags, state or tables, and nothing logged about it."""
    assert config.setup().flashcards is None and parts.installed() == []
    browser = client(world, parts.installed())
    assert not {path for path in build_every_route(browser.app) if "flashcard" in path or path == "/cards"}
    for path in ("/cards", "/api/flashcards/cards", "/api/flashcards/answers?since=2026-12-01"):
        assert browser.get(path, headers=world.user()).status_code == 404, path
    for path in ("/", "/usage"):
        page = browser.get(path, headers=world.user()).text
        assert not [name for name in FLASHCARD_FILES if f"/static/{name}" in page], path
    assert "flashcards" not in browser.get("/api/state", headers=world.user()).json()
    conn = db.connect(tmp_path / "plain.db")
    try:
        db.migrate(conn)
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'flashcard%'").fetchall()
    finally:
        conn.close()
    assert "flashcard" not in caplog.text.replace(str(tmp_path), "").lower()


def test_with_a_flashcards_table_the_part_loads_and_tags_its_pages(fc_world: World) -> None:
    assert flashcards_part.part in parts.installed()
    page = fc_world.client.get("/", headers=fc_world.user()).text
    for name in ("flashcards.css", "flashcards.js", "flashcards-first.js", "fsrs.js"):
        assert f"/static/{name}" in page, name
    conn = db.connect(fc_world.db_path)
    try:
        assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'flashcard%'")} == {
            "flashcard_states", "flashcard_reviews", "flashcard_reviews_by_card", "flashcard_snoozes",
            "flashcard_deck_snoozes", "flashcard_tag_snoozes", "flashcard_change_holds"}
    finally:
        conn.close()


def test_the_part_adds_the_review_columns_an_older_database_lacks(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "old.db")
    try:
        conn.executescript(flashcards.TABLES)
        conn.execute("ALTER TABLE flashcard_reviews DROP COLUMN card_version")
        conn.execute("ALTER TABLE flashcard_reviews DROP COLUMN answer")
        flashcards.create_tables(conn)
        flashcards.create_tables(conn)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(flashcard_reviews)")}
        assert {"card_version", "answer"} <= columns
    finally:
        conn.close()


def test_a_missing_cards_folder_stops_cockpit_at_start(world: World, tmp_path: Path, monkeypatch) -> None:
    setup = config.setup()
    missing = tmp_path / "no-cards"
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, flashcards=config.FlashcardsSetup(
        cards=missing, unlimited_decks=frozenset(), change_item=SESSION_KEY)))
    with pytest.raises(config.SetupError, match=f"\\[flashcards\\].cards is {missing}, which is not a folder"):
        client(world, parts.installed())


@pytest.mark.parametrize("inside_checkout", [False, True])
def test_a_cards_folder_that_is_not_a_checkouts_top_stops_cockpit_at_start(world: World, tmp_path: Path, monkeypatch,
                                                                         inside_checkout: bool) -> None:
    setup = config.setup()
    folder = tmp_path / "outer" / "cards"
    folder.mkdir(parents=True)
    if inside_checkout:
        git(tmp_path / "outer", "init", "-q", "-b", "main")
    monkeypatch.setattr(config, "setup", lambda: dataclasses.replace(setup, flashcards=config.FlashcardsSetup(
        cards=folder, unlimited_decks=frozenset(), change_item=SESSION_KEY)))
    with pytest.raises(config.SetupError, match=f"\\[flashcards\\].cards is {folder}, which is not the top folder"):
        client(world, parts.installed())


def read_flashcards(tmp_path: Path, table: str) -> config.FlashcardsSetup | None:
    path = tmp_path / "setup.toml"
    text = (Path(__file__).parent / "setup.toml").read_text()
    path.write_text(f"{text}\n{table}")
    return config.read_setup(path, parts.setup_tables()).flashcards


def test_the_flashcards_table_is_read(tmp_path: Path) -> None:
    assert read_flashcards(tmp_path, "") is None
    read = read_flashcards(tmp_path, '[flashcards]\ncards = "~/cards"\nunlimited_decks = ["history", "notes"]\n'
                                     'change_item = "todo-12"\n')
    assert read == config.FlashcardsSetup(cards=Path.home() / "cards", unlimited_decks=frozenset({"history", "notes"}),
                                          change_item="todo-12")
    read = read_flashcards(tmp_path, '[flashcards]\ncards = "/srv/cards"\nunlimited_decks = []\nchange_item = "note:x"\n')
    assert read == config.FlashcardsSetup(cards=Path("/srv/cards"), unlimited_decks=frozenset(), change_item="note:x")


@pytest.mark.parametrize(("table", "error"), [
    ('cards = "/c"\nunlimited_decks = []\n', r"missing: change_item; unknown: none"),
    ('cards = "/c"\nunlimited_decks = []\nchange_item = "todo-1"\nnew_per_day = 5\n',
     r"missing: none; unknown: new_per_day"),
    ('cards = "cards"\nunlimited_decks = []\nchange_item = "todo-1"\n', "cards must be an absolute path"),
    ('cards = ""\nunlimited_decks = []\nchange_item = "todo-1"\n', "cards must be an absolute path"),
    ('cards = 3\nunlimited_decks = []\nchange_item = "todo-1"\n', "cards must be an absolute path"),
    ('cards = "/c"\nunlimited_decks = "history"\nchange_item = "todo-1"\n', "unlimited_decks must list deck names"),
    ('cards = "/c"\nunlimited_decks = ["a", "a"]\nchange_item = "todo-1"\n', "unlimited_decks must list deck names"),
    ('cards = "/c"\nunlimited_decks = [" "]\nchange_item = "todo-1"\n', "unlimited_decks must list deck names"),
    ('cards = "/c"\nunlimited_decks = []\nchange_item = " "\n', "change_item must be an item's key"),
    ('cards = "/c"\nunlimited_decks = []\nchange_item = 12\n', "change_item must be an item's key"),
])
def test_a_wrong_flashcards_table_stops_with_the_key_it_names(tmp_path: Path, table: str, error: str) -> None:
    with pytest.raises(config.SetupError, match=error):
        read_flashcards(tmp_path, f"[flashcards]\n{table}")
