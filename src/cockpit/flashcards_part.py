"""The flashcards part (parts.installed, with a [flashcards] table in the setup file): its routes and their request
bodies, over the cards and reviews in flashcards.py."""

from __future__ import annotations

import functools
import logging
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import Field, StrictBool, StrictInt

from cockpit import config, db, flashcards, snooze_words
from cockpit.app import Body, Conn, SnoozeWords
from cockpit.parts import Context, Part, Tags, calendar

log = logging.getLogger(__name__)

TAGS = Tags(styles=("flashcards.css",), scripts=("fsrs.js", "flashcards.js"))


class Review(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"state_before", "comment", "answer"})
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    rating: Annotated[StrictInt, Field(ge=1, le=4)]
    reveal_ms: Annotated[StrictInt, Field(ge=0, le=86_400_000)]
    rate_ms: Annotated[StrictInt, Field(ge=0, le=86_400_000)]
    state_before: dict[str, Any] | None
    state_after: dict[str, Any]
    shown_in: Literal["between_steps", "back_to_back"]
    # The card's version the page showed, 1 for the plain Front and Back. A rating a page queued before versions existed
    # has none and is still saved, with the version unknown.
    card_version: Annotated[StrictInt, Field(ge=1)] | None = None
    looks_good: StrictBool
    comment: Annotated[str, Field(min_length=1, max_length=4000)] | None
    # What the user typed before the answer showed (FLASH-18), for a check of the cards. A rating a page queued
    # before the answer box existed has none and is still saved.
    answer: Annotated[str, Field(min_length=1, max_length=4000)] | None = None
    reviewed_at: Annotated[str, Field(max_length=40)]


class Change(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    card_version: Annotated[StrictInt, Field(ge=1)]
    comment: Annotated[str, Field(min_length=1, max_length=4000)]


class EndHold(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]


class UndoReview(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    # The schedule the rating saved, so Undo leaves a rating made since on another page alone.
    state_after: dict[str, Any]
    # Whether the rating confirmed a new card, which Undo takes back.
    looks_good: StrictBool


class Seed(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    state_after: dict[str, Any]
    reviewed_at: Annotated[str, Field(max_length=40)]


class Drop(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    dropped: StrictBool


class Status(Body):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    # The status the page showed, so a change made since on another page is not overwritten.
    was: Literal["active", "suspended", "dropped"]
    status: Literal["active", "suspended", "dropped"]


class Less(Body):
    kind: Literal["deck", "tag"]
    # A deck folder name, or a tag such as "spanish::verbs", which holds the tags beneath it too.
    name: Annotated[str, Field(min_length=1, max_length=200)]
    less: StrictBool
    # When the user pressed, in ms. Saves can arrive out of order on a slow connection or after a reload; the newest
    # press stays.
    at: Annotated[StrictInt, Field(gt=0)]


class SnoozeTimes(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"until", "ends"})
    until: Annotated[str, Field(max_length=40)] | None
    # The `until` of the snooze to end: Undo or a Waiting row ends only that snooze, not a later one.
    ends: Annotated[str, Field(max_length=40)] | None


class Snooze(SnoozeTimes):
    card_id: Annotated[str, Field(pattern=flashcards.CARD_ID)]
    # The user's own words for when it comes back, with `until` the stand-in time while Claude reads them. Pages from
    # before typed times send none.
    words: SnoozeWords | None = None
    # A wake of a typed snooze names its read: the read may have moved the snooze since the page last saw it, so
    # `ends` alone would miss.
    read_id: Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")] | None = None


class SnoozeDeck(SnoozeTimes):
    # Any deck folder name; one with no cards is refused.
    deck: Annotated[str, Field(min_length=1, max_length=200)]


class SnoozeTag(SnoozeTimes):
    # A tag such as "history::rome"; it holds the tags beneath it too. One no card has, itself or beneath it, is refused.
    tag: Annotated[str, Field(min_length=1, max_length=200)]


class CardNoMic(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"until"})
    card_id: Annotated[str, Field(min_length=1, max_length=200)]
    # Until when the user has no microphone; null ends it, as Undo does.
    until: Annotated[str, Field(max_length=40)] | None
    # Whether the card is tagged as needing a microphone from now on: false on the Undo of the press that tagged it.
    needs_mic: StrictBool


class NewToday(Body):
    day: Annotated[str, Field(max_length=40)]
    # Added to the stored count, so a page that read an older count adds its cards rather than setting fewer.
    more: Annotated[StrictInt, Field(ge=0, le=1000)]
    enough: StrictBool


class Settings(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"paused_until"})
    shift: Annotated[StrictInt, Field(ge=-(len(flashcards.NOTCHES) - 1), le=len(flashcards.NOTCHES) - 1)]
    back_to_back: StrictBool
    paused_until: Annotated[str, Field(max_length=40)] | None


def part(context: Context) -> Part:
    """The flashcards part, for a setup with a [flashcards] table (parts.installed); a cards folder that is missing, or
    is not the top folder of a git checkout, stops Cockpit at start."""
    setup = config.setup().flashcards
    if setup is None:
        raise ValueError("the flashcards part needs a [flashcards] table in the setup")
    if not setup.cards.is_dir():
        raise config.SetupError(f"[flashcards].cards is {setup.cards}, which is not a folder; make it the cards' "
                                "checkout, or leave the [flashcards] table out for no flashcards")
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=setup.cards, capture_output=True, text=True,
                         timeout=30, check=False)
    if top.returncode != 0 or Path(top.stdout.removesuffix("\n")).resolve() != setup.cards.resolve():
        raise config.SetupError(f"[flashcards].cards is {setup.cards}, which is not the top folder of a git checkout; "
                                "Cockpit commits the cards' changes there")
    deck = flashcards.Deck(setup.cards)
    user = [Depends(context.user_only)]
    conn = db.connect(context.db_path)
    try:
        flashcards.create_tables(conn)
        cut = flashcards.cut_reads(conn)
    finally:
        conn.close()
    if cut:
        log.error("woke %d snoozed flashcards whose typed times a restart left unread", cut)

    def read_words(card_id: str, read_id: str, words: SnoozeWords, started: datetime) -> None:
        until, reason = None, ""
        try:
            until = snooze_words.read(words.text, ZoneInfo(words.tz), started, calendar(started))
        except snooze_words.Unread as exc:
            reason = str(exc)
        except Exception:
            log.exception("reading the flashcard snooze words %r failed", words.text)
            reason = "Cockpit could not read the time"
        conn = db.connect(context.db_path)
        try:
            flashcards.settle_read(conn, card_id, read_id, until, reason)
        finally:
            conn.close()

    def register(app: FastAPI) -> None:
        @app.post("/api/flashcards/review", dependencies=user)
        def post_review(body: Review, conn: Conn) -> dict[str, Any]:
            state, message_id = flashcards.review(conn, deck, body, context.checkouts_dir, datetime.now(UTC),
                                                  setup.change_item)
            if message_id is not None:
                context.deliver(message_id)
            return {"state": state}

        @app.post("/api/flashcards/change", dependencies=user)
        def post_change(body: Change, conn: Conn) -> dict[str, bool]:
            context.deliver(flashcards.send_change(conn, deck, body, context.checkouts_dir, setup.change_item))
            return {"ok": True}

        @app.post("/api/flashcards/end-hold", dependencies=user)
        def post_end_hold(body: EndHold, conn: Conn) -> dict[str, bool]:
            flashcards.end_hold(conn, body)
            return {"ok": True}

        @app.post("/api/flashcards/undo-review", dependencies=user)
        def post_undo_review(body: UndoReview, conn: Conn) -> dict[str, bool]:
            flashcards.undo_review(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/seed", dependencies=user)
        def post_seed(body: Seed, conn: Conn) -> dict[str, bool]:
            flashcards.seed(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/drop", dependencies=user)
        def post_drop(body: Drop, conn: Conn) -> dict[str, bool]:
            flashcards.drop(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/snooze", dependencies=user)
        def post_snooze(body: Snooze, background: BackgroundTasks, conn: Conn) -> dict[str, str | None]:
            started = datetime.now(UTC)
            read_id = flashcards.snooze(conn, deck, body)
            if read_id is not None and body.words is not None:
                background.add_task(read_words, body.card_id, read_id, body.words, started)
            # The page that sent the words knows its read by this id in the board's snooze_reads.
            return {"read_id": read_id}

        @app.post("/api/flashcards/snooze-deck", dependencies=user)
        def post_snooze_deck(body: SnoozeDeck, conn: Conn) -> dict[str, bool]:
            flashcards.snooze_deck(conn, deck, body)
            return {"ok": True}

        @app.get("/api/flashcards/answers")
        def get_answers(conn: Conn, since: Annotated[date, Query()]) -> list[dict[str, Any]]:
            return flashcards.answers(conn, deck.cards(), since)

        @app.post("/api/flashcards/snooze-tag", dependencies=user)
        def post_snooze_tag(body: SnoozeTag, conn: Conn) -> dict[str, bool]:
            flashcards.snooze_tag(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/no-mic", dependencies=user)
        def post_no_mic(body: CardNoMic, conn: Conn) -> dict[str, bool]:
            flashcards.no_mic(conn, deck, body, datetime.now(UTC))
            return {"ok": True}

        @app.get("/cards")
        def cards_page(request: Request) -> HTMLResponse:
            return context.scoped_page(request, context.framed_page("cards.html"))

        @app.get("/api/flashcards/cards", dependencies=user)
        def get_cards(conn: Conn) -> dict[str, Any]:
            return flashcards.card_list(conn, deck.cards(), datetime.now(UTC), config.setup().timezone,
                                        setup.unlimited_decks)

        @app.post("/api/flashcards/status", dependencies=user)
        def post_status(body: Status, conn: Conn) -> dict[str, bool]:
            flashcards.set_status(conn, deck, body)
            return {"ok": True}

        @app.put("/api/flashcards/less", dependencies=user)
        def put_less(body: Less, conn: Conn) -> dict[str, list[str]]:
            return flashcards.save_less(conn, deck.cards(), body)

        @app.post("/api/flashcards/new-today", dependencies=user)
        def post_new_today(body: NewToday, conn: Conn) -> dict[str, Any]:
            return flashcards.save_new_today(conn, deck.cards(), setup.unlimited_decks, body, datetime.now(UTC),
                                             config.setup().timezone)

        @app.put("/api/flashcards/settings", dependencies=user)
        def put_settings(body: Settings, conn: Conn) -> dict[str, Any]:
            return flashcards.save_settings(conn, body)

    return Part(register=register, page_tags={"index.html": TAGS}, state=lambda now, is_user: {},
                page_fields=functools.partial(flashcards.page_fields, setup.cards, setup.unlimited_decks),
                first_scripts=("flashcards-first.js",))
