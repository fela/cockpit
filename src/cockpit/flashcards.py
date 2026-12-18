"""The flashcards part (SPEC FLASH): the user's cards from the setup's [flashcards] cards folder (docs/FLASHCARDS.md),
shown one at a time between the steps on the main page and scheduled by FSRS-7 in the browser (static/fsrs.js, built
from fsrs/). The part runs only when the setup file has a [flashcards] table.

The card files are the source of truth for what a card says; their reviews and scheduling state live here, by card id.
Confirming a new card at its first rating, and Drop, edit one front-matter line of the card's file and commit it on the cards repo's main branch.
Snooze keeps one card, one deck or one tag out of reviews until a time, or pauses them all (settings' paused_until); a
card snoozed in the user's own words sleeps until a stand-in time while Claude reads them, as a step's (SPEC VIEW-29).
Undo of a rating takes it back while it is the card's last. Ask for a change sends the comment to the flashcards
session, the one on the setup's change_item, with the rating or on its own."""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import subprocess
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from markdown_it import MarkdownIt
from pydantic import Field, StrictBool, StrictInt

from cockpit import config, db, render, snooze_words, store
from cockpit.app import Body, Conn, SnoozeWords
from cockpit.parts import Context, Part, Tags, calendar

log = logging.getLogger(__name__)

SCHEDULER = "FSRS-7"
VERSION = "ts-fsrs 6.0.1"
# One card every this many finished steps, from fewest to most cards; Fewer and More move one notch, and More past the
# last one shows the due cards back to back, ahead of every step, whatever the due count (FLASH-11).
NOTCHES = (5, 3, 2, 1)
# The step events that finish a step for the pace count.
FINISHED_KINDS = ("step.done", "step.dismiss", "step.hand_off", "step.ran", "step.allowed", "step.snooze")
# A learning or relearning card reviewed this recently is mid-session: it shows when due, even paused or after Fewer.
# FSRS's learning steps are at most 10 minutes apart, so an hour covers a session; a card left in a learning step since
# an earlier session waits for the pace like any due card, so Fewer and More still hold the morning after a long run.
SHORT_TERM = timedelta(hours=1)
# The page's clock may run a little ahead of the server's.
CLOCK_SLACK = timedelta(seconds=60)
# Cards the page gets ahead, so the next one shows the moment the last is rated, also when cards come back to back
# faster than the page reads the state again.
AHEAD = 10
# Cards mid-session that come due this soon go to the page too, so a rating made before the page reads the state again
# still counts a card that came due since (FLASH-17).
COMING = timedelta(minutes=10)
# New cards a day before Cockpit asks the user whether to take more (FLASH-26). A new card is one never rated or
# confirmed; it counts toward the day of its first rating. The setup's unlimited_decks have no limit (FLASH-12).
NEW_PER_DAY = 100
# Once the day's new cards are done and more wait, the next one asks the user how many more to take today, if any
# (FLASH-26): {"day": the review day's start, "today": the day's new cards in all, "enough": whether the user wants no
# more today}.
NEW_TODAY_KEY = "flashcard_new_today"
# Due cards are mixed (FLASH-27): the decks take turns, and within a deck the groups of its cards' first tag take turns,
# each turn going to the one that has gone longest since its last, in the last MIX_HISTORY reviews and the cards picked
# ahead of it. A deck or tag the user sets to "Less often" on the Cards page waits LESS_OFTEN times as long, so it gets
# about one turn for every LESS_OFTEN of each other's while they have cards due, and every turn when they have none.
MIX_HISTORY = 500
LESS_OFTEN = 3
# {"decks": {deck: {"less": bool, "at": ms}}, "tags": {tag: {...}}}; `at` is when the user pressed, so a save arriving
# after a newer one is dropped.
LESS_KEY = "flashcard_less"
# As in Anki, the review day starts at 4:00 local time, so reviews late at night still count for the day before.
DAY_START = timedelta(hours=4)
GIT_TRIES = 10
SETTINGS_KEY = "flashcard_settings"

# The part's tables, which it creates as it starts, so a setup without flashcards has none (as the hub's own table,
# hub_left.create_table). flashcard_states holds each card's FSRS card as ts-fsrs keeps it (JSON) and when it is due,
# by the card's id. flashcard_reviews logs every rating with its timings, the card's state before and after, the
# scheduler that worked it out, where the card showed, which of the card's versions it showed (card_version, 1 for the
# plain Front and Back; empty on rows that show no card) and the answer the user typed before the answer showed
# (answer, empty when none, SPEC FLASH-18). A seed row records a confirmation made before Cockpit's first review as
# that review, rated Good; drop and undrop rows record Drop and its Undo; Undo of a rating deletes its row.
# flashcard_snoozes, flashcard_deck_snoozes and flashcard_tag_snoozes keep a card, a deck, or a tag with the tags
# beneath it out of reviews until their time. flashcard_change_holds keeps a card out of reviews after a change request
# sent without a rating, until an edit changes its text (`card_text`, the text when asked), so it comes back to check.
TABLES = """
CREATE TABLE IF NOT EXISTS flashcard_states (
    card_id TEXT PRIMARY KEY,
    card TEXT NOT NULL,
    due TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS flashcard_reviews (
    id INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('review', 'seed', 'drop', 'undrop')),
    rating INTEGER CHECK (rating BETWEEN 1 AND 4),
    reveal_ms INTEGER,
    rate_ms INTEGER,
    state_before TEXT,
    state_after TEXT,
    scheduler TEXT NOT NULL,
    version TEXT NOT NULL,
    shown_in TEXT,
    card_version INTEGER,
    answer TEXT,
    CHECK ((kind IN ('review', 'seed')) = (rating IS NOT NULL AND state_after IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS flashcard_reviews_by_card ON flashcard_reviews(card_id, reviewed_at);
CREATE TABLE IF NOT EXISTS flashcard_snoozes (card_id TEXT PRIMARY KEY, until TEXT NOT NULL, snoozed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flashcard_deck_snoozes (deck TEXT PRIMARY KEY, until TEXT NOT NULL, snoozed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flashcard_tag_snoozes (tag TEXT PRIMARY KEY, until TEXT NOT NULL, snoozed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flashcard_change_holds (
    card_id TEXT PRIMARY KEY, card_text TEXT NOT NULL, asked_at TEXT NOT NULL
);
"""


def create_tables(conn: sqlite3.Connection) -> None:
    """Create the part's tables that are missing and add the columns an older flashcard_reviews lacks (part, as it
    starts). Each check and its change share one write transaction, so two servers starting at once add a column once."""
    conn.executescript(TABLES)
    with db.transaction(conn):
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(flashcard_reviews)")}
        if "card_version" not in columns:
            conn.execute("ALTER TABLE flashcard_reviews ADD COLUMN card_version INTEGER")
        if "answer" not in columns:
            conn.execute("ALTER TABLE flashcard_reviews ADD COLUMN answer TEXT")
# When the steps the pace counts began: the last card's review or drop.
COUNTED_KEY = "flashcard_counted_from"
WOKEN_KEY = "flashcard_woken"
BROUGHT_BACK_KEY = "flashcard_brought_back"
# The cards snoozed in the user's own words in the last READ_KEPT, by card id: the words, the read's id, its status
# ("reading", "read" or "unread"), the time the card sleeps until and, when unread, the reason.
READS_KEY = "flashcard_snooze_reads"
READ_KEPT = timedelta(days=1)
READ_CUT = "Cockpit restarted before it read the time"
CARD_ID = r"^[a-z0-9][a-z0-9-]{0,119}$"
STATUSES = ("draft", "active", "suspended", "dropped")

TAGS = Tags(styles=("flashcards.css",), scripts=("fsrs.js", "flashcards.js"))

# HTML stays escaped and images embed nothing remote.
_markdown = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
_markdown.validateLink = lambda url: url.strip().lower().startswith(render.ALLOWED_LINK_PREFIXES)  # ty: ignore[invalid-assignment]
_SECTION = re.compile(r"^## ((?:Front|Back)(?: [0-9]+)?|Explanation)[ \t]*$", re.MULTILINE)


class CardError(ValueError):
    """A card file this part cannot read."""


@dataclass(frozen=True)
class Card:
    id: str
    deck: str
    # The file, relative to the cards repo.
    path: str
    status: str
    created: datetime
    confirmed: datetime | None
    # Each version's front and back, the plain Front and Back first. The versions are one card with one schedule, and
    # each review shows the next one in turn, so the user recalls the idea rather than one wording.
    versions: tuple[tuple[str, str], ...]
    explanation: str
    # Hierarchical tags such as "history::rome::empire"; snoozing a tag snoozes the tags beneath it too.
    tags: tuple[str, ...]


def _time(text: str, field: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
        if value.tzinfo is not None:
            return value.astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise CardError(f"{field} is not a time: {text!r}") from error
    raise CardError(f"{field} has no time zone: {text!r}")


def iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _tags(text: str) -> tuple[str, ...]:
    if not (text.startswith("[") and text.endswith("]")):
        raise CardError(f"tags must be a list in brackets: {text!r}")
    return tuple(tag for tag in (part.strip() for part in text[1:-1].split(",")) if tag)


def parse(repo: Path, path: Path) -> Card:
    """The card in `path` (docs/FLASHCARDS.md), or CardError."""
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise CardError("no front matter")
    end = lines.index("---", 1)
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        key, colon, value = line.partition(":")
        if not colon:
            raise CardError(f"front matter line without a colon: {line!r}")
        fields[key.strip()] = value.strip()
    for key in ("id", "deck", "type", "status", "created", "confirmed"):
        if key not in fields:
            raise CardError(f"no {key}")
    if fields["id"] != path.stem or fields["deck"] != path.parent.name:
        raise CardError(f"id {fields['id']!r} and deck {fields['deck']!r} must match the file's name and folder")
    if not re.match(CARD_ID, fields["id"]):
        raise CardError(f"id {fields['id']!r} is not lowercase letters, digits and dashes")
    if fields["type"] != "basic":
        raise CardError(f"type {fields['type']!r}: Cockpit shows basic cards only")
    if fields["status"] not in STATUSES:
        raise CardError(f"status {fields['status']!r} is not one of {', '.join(STATUSES)}")
    body = "\n".join(lines[end + 1:])
    parts = _SECTION.split(body)
    sections = {parts[index]: parts[index + 1].strip() for index in range(1, len(parts), 2)}
    if len(sections) != (len(parts) - 1) // 2:
        raise CardError("a section appears twice")
    versions: list[tuple[str, str]] = []
    while True:
        number = len(versions) + 1
        front, back = ("Front", "Back") if number == 1 else (f"Front {number}", f"Back {number}")
        if number > 1 and front not in sections and back not in sections:
            break
        if not sections.get(front) or not sections.get(back):
            raise CardError(f"{front} and {back} must both have text")
        versions.append((sections[front], sections[back]))
    numbered = {f"{side} {number}" for number in range(2, len(versions) + 1) for side in ("Front", "Back")}
    if unread := sorted(set(sections) - {"Front", "Back", "Explanation"} - numbered):
        raise CardError(
            f"{', '.join(unread)}: versions after the plain Front and Back are numbered 2, 3 and on, without gaps"
        )
    return Card(
        id=fields["id"],
        deck=fields["deck"],
        path=path.relative_to(repo).as_posix(),
        status=fields["status"],
        created=_time(fields["created"], "created"),
        confirmed=_time(fields["confirmed"], "confirmed") if fields["confirmed"] else None,
        versions=tuple(versions),
        explanation=sections.get("Explanation", ""),
        tags=_tags(fields["tags"]) if "tags" in fields else (),
    )


class Deck:
    """The cards repo's cards, each file read again only once it changes, so a bad file logs its error once."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self._read: dict[Path, tuple[tuple[int, int], Card | None]] = {}
        self._clashes: dict[str, tuple[Path, ...]] = {}

    def cards(self) -> dict[str, Card]:
        """Each card by its id; an id that two or more files share is left out, since its reviews could belong to any."""
        found: dict[str, list[tuple[Path, Card]]] = {}
        seen: dict[Path, tuple[tuple[int, int], Card | None]] = {}
        for path in sorted(self.repo.glob("cards/*/*.md")):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue  # deleted since the glob listed it
            version = (stat.st_mtime_ns, stat.st_size)
            kept = self._read.get(path)
            if kept is not None and kept[0] == version:
                card = kept[1]
            else:
                try:
                    card = parse(self.repo, path)
                except FileNotFoundError:
                    continue  # deleted since its stat; uncached, so a file put back the same is read again
                except (CardError, UnicodeDecodeError) as error:
                    log.error("flashcard %s is left out of reviews: %s", path, error)
                    card = None
            seen[path] = (version, card)
            if card is not None:
                found.setdefault(card.id, []).append((path, card))
        self._read = seen
        clashes = {card_id: tuple(path for path, _ in copies) for card_id, copies in found.items() if len(copies) > 1}
        for card_id, paths in clashes.items():
            if self._clashes.get(card_id) != paths:
                log.error("flashcard id %s is left out of reviews: %s all use it", card_id, ", ".join(map(str, paths)))
        self._clashes = clashes
        return {card_id: copies[0][1] for card_id, copies in found.items() if len(copies) == 1}

    def card(self, card_id: str) -> Card:
        card = self.cards().get(card_id)
        if card is None:
            raise store.NotFound(f"no flashcard {card_id}")
        return card


def _git(repo: Path, *args: str) -> str:
    """Run git in the cards repo; another process holding its index lock gets a few moments to let go."""
    for attempt in range(GIT_TRIES):
        result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=30, check=False)
        if result.returncode == 0:
            return result.stdout
        if "index.lock" in result.stderr and attempt + 1 < GIT_TRIES:
            time.sleep(0.2)
            continue
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {result.stderr.strip()}")
    raise AssertionError("unreachable")


def set_field(repo: Path, card: Card, field: str, value: str, message: str) -> None:
    """Rewrite one front-matter line of the card's file and commit only that file on main."""
    branch = _git(repo, "symbolic-ref", "--short", "HEAD").strip()
    if branch != "main":
        raise store.Conflict(f"the flashcards repo is on {branch}, not main; try again once it is back on main")
    if _git(repo, "status", "--porcelain", "--", card.path).strip():
        raise store.Conflict(f"{card.path} has changes not yet committed; try again once they are")
    path = repo / card.path
    original = path.read_text(encoding="utf-8")
    lines = original.split("\n")
    end = lines.index("---", 1)
    found = [index for index in range(1, end) if lines[index].partition(":")[0].strip() == field]
    if len(found) != 1:
        raise store.Conflict(f"{card.path} has {len(found)} {field} lines, not one")
    lines[found[0]] = f"{field}: {value}" if value else f"{field}:"
    path.write_text("\n".join(lines), encoding="utf-8")
    try:
        _git(repo, "add", "--", card.path)
        _git(repo, "commit", "-q", "-m", message, "--", card.path)
    except BaseException:
        # The caller's database writes roll back with this, so the file goes back too, first in case the reset fails.
        path.write_text(original, encoding="utf-8")
        _git(repo, "reset", "-q", "--", card.path)
        raise


def _stored(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {row["card_id"]: json.loads(row["card"]) for row in conn.execute("SELECT card_id, card FROM flashcard_states")}


def _due(state: dict[str, Any]) -> datetime:
    return _time(state["dueAt"], "dueAt")


def _short_term(state: dict[str, Any], now: datetime) -> bool:
    last = state.get("lastReviewAt")
    return state["state"] in (1, 3) and last is not None and now - _time(last, "lastReviewAt") < SHORT_TERM


def settings(conn: sqlite3.Connection) -> dict[str, Any]:
    # Settings saved before FLASH-11 have no back_to_back.
    return {"shift": 0, "paused_until": None, "back_to_back": False} | (db.kv_get(conn, SETTINGS_KEY) or {})


def finished_steps(conn: sqlite3.Connection, since: str) -> int:
    marks = ", ".join("?" for _ in FINISHED_KINDS)
    return conn.execute(
        f"""SELECT COUNT(DISTINCT step_id) FROM events
            WHERE actor = 'user' AND step_id IS NOT NULL AND at > ? AND kind IN ({marks})
            AND (kind != 'step.snooze' OR json_extract(data, '$.aside'))""",
        (since, *FINISHED_KINDS),
    ).fetchone()[0]


def _shown(conn: sqlite3.Connection, card: Card, state: dict[str, Any] | None) -> dict[str, Any]:
    reviews = conn.execute(
        "SELECT COUNT(*) FROM flashcard_reviews WHERE card_id = ? AND kind IN ('review', 'seed')", (card.id,),
    ).fetchone()[0]
    version = reviews % len(card.versions) + 1
    front, back = card.versions[version - 1]
    return {
        "id": card.id,
        "deck": card.deck,
        "new": card.confirmed is None,
        "version": version,
        "front": _markdown.render(front),
        "back": _markdown.render(back),
        "explanation": _markdown.render(card.explanation),
        "tags": list(card.tags),
        "state": state,
    }


def _review_day_start(now: datetime, zone: ZoneInfo) -> datetime:
    day = (now.astimezone(zone) - DAY_START).date()
    return datetime(day.year, day.month, day.day, tzinfo=zone) + DAY_START


def _new_today(conn: sqlite3.Connection, now: datetime, zone: ZoneInfo) -> dict[str, Any]:
    """Today's new-card choice: how many new cards in all, and whether the user wants no more."""
    day = iso(_review_day_start(now, zone))
    saved = db.kv_get(conn, NEW_TODAY_KEY)
    if saved is not None and saved["day"] == day:
        return saved
    return {"day": day, "today": NEW_PER_DAY, "enough": False}


def _started_today(conn: sqlite3.Connection, cards: dict[str, Card], now: datetime, zone: ZoneInfo,
                   unlimited: frozenset[str]) -> list[Card]:
    """The limited decks' new cards first rated today, in the order they were."""
    start = _review_day_start(now, zone)
    # A card's first rating is its only one with no state before it. A rating's time may run up to CLOCK_SLACK ahead,
    # so the day also has an end.
    rows = conn.execute(
        """SELECT card_id FROM flashcard_reviews
        WHERE kind = 'review' AND state_before IS NULL AND reviewed_at >= ? AND reviewed_at < ?
        GROUP BY card_id ORDER BY MIN(reviewed_at)""",
        (iso(start), iso(start + timedelta(days=1))),
    )
    return [cards[row["card_id"]] for row in rows
            if row["card_id"] in cards and cards[row["card_id"]].deck not in unlimited]


def _new_left(started: list[Card], today: int) -> int:
    """How many more of `today` new cards from the limited decks may show today."""
    return max(today - len(started), 0)


def _snoozed(conn: sqlite3.Connection, now: datetime) -> dict[str, datetime]:
    """Each card snoozed now, with when it comes back."""
    rows = ((row["card_id"], _time(row["until"], "until"))
            for row in conn.execute("SELECT card_id, until FROM flashcard_snoozes"))
    return {card_id: until for card_id, until in rows if until > now}


def _snoozed_decks(conn: sqlite3.Connection, now: datetime) -> dict[str, datetime]:
    rows = ((row["deck"], _time(row["until"], "until"))
            for row in conn.execute("SELECT deck, until FROM flashcard_deck_snoozes"))
    return {deck: until for deck, until in rows if until > now}


def _snoozed_tags(conn: sqlite3.Connection, now: datetime) -> dict[str, datetime]:
    rows = ((row["tag"], _time(row["until"], "until"))
            for row in conn.execute("SELECT tag, until FROM flashcard_tag_snoozes"))
    return {tag: until for tag, until in rows if until > now}


def under(tag: str, held: str) -> bool:
    """Whether `tag` is `held` or a tag beneath it: "history::rome::empire" is under "history::rome", "history::romania" is not."""
    return tag == held or tag.startswith(held + "::")


def _less(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """The decks and the tags set to show less often."""
    saved = db.kv_get(conn, LESS_KEY) or {"decks": {}, "tags": {}}
    return ({deck for deck, entry in saved["decks"].items() if entry["less"]},
            {tag for tag, entry in saved["tags"].items() if entry["less"]})


def _group(card: Card) -> str:
    """The group a card takes turns with inside its deck: its first tag, leaving out what it needs to be shown."""
    return next((tag for tag in card.tags if not tag.startswith("needs::")), "")


def _recent(conn: sqlite3.Connection, cards: dict[str, Card]) -> list[Card]:
    """The cards of the last MIX_HISTORY reviews, oldest first."""
    rows = conn.execute(
        "SELECT card_id FROM flashcard_reviews WHERE kind = 'review' ORDER BY id DESC LIMIT ?",
        (MIX_HISTORY,),
    ).fetchall()
    return [cards[row["card_id"]] for row in reversed(rows) if row["card_id"] in cards]


def mix(waiting: list[tuple[datetime, Card]], recent: list[Card], less: tuple[set[str], set[str]]) -> list[Card]:
    """`waiting` in the order to show them (FLASH-27): the deck, then the group within it, whose turn it is, and in it
    the card waiting longest. A turn goes to the one that has gone longest since its last turn in `recent` (oldest first)
    and in the cards picked so far, one set to less often waiting LESS_OFTEN times as long; on a tie, a normal one before
    a less often one, then the one whose card waits longest."""
    less_decks, less_tags = less

    def cost(card: Card) -> int:
        slow = card.deck in less_decks or any(under(tag, held) for tag in card.tags for held in less_tags)
        return LESS_OFTEN if slow else 1

    # A group is a deck's cards of one first tag and one cost, so a less often tag under a normal first tag takes its
    # own, fewer turns.
    def group(card: Card) -> tuple[str, str, int]:
        return card.deck, _group(card), cost(card)

    # Decks count turns on one clock, and a deck's groups on the deck's own, so a deck's groups keep their order while
    # the other decks take turns. A deck or group not shown in `recent` last took a turn at 0.
    clock = 0
    deck_clock: Counter[str] = Counter()
    deck_turn: Counter[str] = Counter()
    group_turn: Counter[tuple[str, str, int]] = Counter()

    def take(key: tuple[str, str, int]) -> None:
        nonlocal clock
        clock += 1
        deck_clock[key[0]] += 1
        deck_turn[key[0]] = clock
        group_turn[key] = deck_clock[key[0]]

    for card in recent:
        take(group(card))
    pending: dict[str, dict[tuple[str, str, int], deque[tuple[datetime, Card]]]] = {}
    for when, card in sorted(waiting, key=lambda entry: (entry[0], entry[1].id)):
        pending.setdefault(card.deck, {}).setdefault(group(card), deque()).append((when, card))

    def next_group(deck: str) -> tuple[str, str, int]:
        groups = pending[deck]
        return min(groups, key=lambda key: (
            -(deck_clock[deck] - group_turn[key] + 1) / key[2], key[2], groups[key][0][0], key[1]))

    def deck_cost(deck: str) -> int:
        return min(key[2] for key in pending[deck])

    ahead = {deck: next_group(deck) for deck in pending}
    order = []
    while ahead:
        # A deck waits longer only when all its cards due are less often, so a less often tag's turns come out of its
        # own deck's, never the other decks'.
        deck = min(ahead, key=lambda deck: (
            -(clock - deck_turn[deck] + 1) / deck_cost(deck), deck_cost(deck), pending[deck][ahead[deck]][0][0], deck))
        key = ahead[deck]
        _, card = pending[deck][key].popleft()
        order.append(card)
        take(key)
        if not pending[deck][key]:
            del pending[deck][key]
        if pending[deck]:
            ahead[deck] = next_group(deck)
        else:
            del ahead[deck]
    return order


def snooze_reads(conn: sqlite3.Connection, now: datetime) -> dict[str, dict[str, str]]:
    reads = db.kv_get(conn, READS_KEY) or {}
    return {card_id: entry for card_id, entry in reads.items() if _time(entry["at"], "at") > now - READ_KEPT}


def _text(card: Card) -> str:
    """What an edit of the card changes: its versions, explanation and tags, not its status or confirmation."""
    return json.dumps([card.versions, card.explanation, card.tags])


def _holds(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["card_id"]: row for row in conn.execute("SELECT * FROM flashcard_change_holds")}


def _end_hold(conn: sqlite3.Connection, card_id: str) -> None:
    conn.execute("DELETE FROM flashcard_change_holds WHERE card_id = ?", (card_id,))


def _resting(snoozed: dict[str, datetime], snoozed_decks: dict[str, datetime],
             snoozed_tags: dict[str, datetime]) -> Callable[[Card], bool]:
    """Whether a card stays out of reviews: not active, or snoozed alone, with its deck or with a tag. A snoozed card
    stays out even mid-session: the user chose it."""
    return lambda card: (card.status != "active" or card.id in snoozed or card.deck in snoozed_decks
                         or any(under(tag, held) for tag in card.tags for held in snoozed_tags))


def _new_order(conn: sqlite3.Connection, limited: list[Card], started: list[Card],
               less: tuple[set[str], set[str]]) -> list[Card]:
    """The new cards of the limited decks in the order they take today's slots: mixed as the due cards are, with the card
    just brought back first. The ones `started` today are mixed in and then left out, so the order stays the same
    whichever of today's cards the user reviews first."""
    woken = db.kv_get(conn, WOKEN_KEY)
    done = {card.id for card in started}
    order = mix([(card.created, card) for card in limited + started], [], less)
    return sorted((card for card in order if card.id not in done), key=lambda card: card.id != woken)


def board(conn: sqlite3.Connection, cards: dict[str, Card], now: datetime, zone: ZoneInfo,
          unlimited: frozenset[str]) -> dict[str, Any]:
    """What the main page needs to show the next card: the cards due first, how many are due, the pace and whether a
    card is ready to show between steps, and the confirmed cards still waiting for their first review's record."""
    stored = _stored(conn)
    less = _less(conn)
    recent = _recent(conn, cards)
    snoozed = _snoozed(conn, now)
    snoozed_decks = _snoozed_decks(conn, now)
    snoozed_tags = _snoozed_tags(conn, now)
    resting = _resting(snoozed, snoozed_decks, snoozed_tags)
    holds = _holds(conn)
    # Cards whose change request is still waiting for its edit, and cards edited since, which come back right after
    # the cards mid-session; an edited card mid-session goes among those.
    held: list[Card] = []
    edited: list[Card] = []
    due: list[tuple[bool, datetime, Card]] = []
    coming: list[tuple[datetime, Card]] = []
    limited: list[Card] = []
    seed = []
    for card in cards.values():
        if resting(card):
            continue
        state = stored.get(card.id)
        if state is None and card.confirmed is not None:
            seed.append({"id": card.id, "confirmed": iso(card.confirmed)})
            continue
        hold = holds.get(card.id)
        if hold is not None:
            if hold["card_text"] == _text(card):
                held.append(card)
            elif state is not None and _short_term(state, now):
                due.append((False, _due(state), card))
            else:
                edited.append(card)
            continue
        if state is not None:
            when, short = _due(state), _short_term(state, now)
        else:
            if card.deck not in unlimited:
                if card.created <= now:
                    limited.append(card)
                continue
            when, short = card.created, False
        if when <= now:
            due.append((not short, when, card))
        elif short and when <= now + COMING:
            coming.append((when, card))
    woken = db.kv_get(conn, WOKEN_KEY)
    # Then the new cards, as many as today's limit has left.
    started = _started_today(conn, cards, now, zone, unlimited)
    limited = _new_order(conn, limited, started, less)
    new_today = _new_today(conn, now, zone)
    left = _new_left(started, new_today["today"])
    # New cards the user brought back from their change show now, even past today's limit, and after an Undo that
    # returns one; other wakes keep the limit.
    brought_back = set(db.kv_get(conn, BROUGHT_BACK_KEY) or [])
    shown = limited[:left] + [card for card in limited[left:] if card.id in brought_back]
    waiting = [card for card in limited[left:] if card.id not in brought_back]
    due.extend((True, card.created, card) for card in shown)
    # Then cards mid-session, the most overdue first, then the rest mixed.
    short = [card for _, _, card in sorted((entry for entry in due if not entry[0]),
                                           key=lambda entry: (entry[1], entry[2].id))]
    mixed = mix([(when, card) for regular, when, card in due if regular], recent, less)
    edited.sort(key=lambda card: (holds[card.id]["asked_at"], card.id))
    queue = sorted([(False, card) for card in short] + [(True, card) for card in edited]
                   + [(True, card) for card in mixed], key=lambda entry: entry[1].id != woken)
    # Last, while new cards wait past today's, the next of them asks how many more to take today.
    asking = waiting[0] if waiting and not new_today["enough"] else None
    reviewable = len(queue)
    if asking is not None:
        queue.append((True, asking))
    chosen = settings(conn)
    base = 3 if reviewable <= 20 else 2 if reviewable <= 50 else 1
    notch = min(max(NOTCHES.index(base) + chosen["shift"], 0), len(NOTCHES) - 1)
    pace = 0 if chosen["back_to_back"] else NOTCHES[notch]
    paused_until = chosen["paused_until"]
    paused = paused_until is not None and _time(paused_until, "paused_until") > now
    counted_from = db.kv_get(conn, COUNTED_KEY)
    steps = None if counted_from is None else finished_steps(conn, counted_from)
    # A card mid-session waits for the pace like any other, so Fewer holds right after cards back to back (FLASH-3);
    # it still comes first and comes while all cards are snoozed.
    ready = bool(queue) and (steps is None or steps >= pace) and (not paused or any(not regular for regular, _ in queue))
    start = _review_day_start(now, zone)
    reads = snooze_reads(conn, now)
    return {
        "cards": [_shown(conn, card, stored.get(card.id))
                  | ({"ask_more": {"day": new_today["day"], "today": new_today["today"],
                                   "waiting": len(waiting)}} if card is asking else {})
                  for _, card in queue[:AHEAD]],
        "due": reviewable,
        # Cards mid-session not due yet, soonest first, for the page to count once due.
        "coming": [_shown(conn, card, stored[card.id])
                   for _, card in sorted(coming, key=lambda entry: (entry[0], entry[1].id))[:AHEAD]],
        # For a page loaded before FLASH-27, which reads these and fails without them, until it reloads.
        "deck_rank": {card.deck: 0 for card in cards.values()},
        "last_decks": [],
        # The card brought back from Waiting or by Undo, which the page keeps first too.
        "woken": woken,
        "seed": seed,
        "base": base,
        "pace": pace,
        "shift": chosen["shift"],
        "back_to_back": chosen["back_to_back"],
        "paused_until": paused_until if paused else None,
        "day_ends": [iso(start + timedelta(days=days)) for days in range(1, 8)],
        # For the Waiting list, where pressing a card brings it back now.
        "snoozed": [
            {"id": card_id, "deck": cards[card_id].deck,
             "front": _shown(conn, cards[card_id], None)["front"], "until": iso(until),
             "reading": reads.get(card_id, {}).get("status") == "reading"}
            for card_id, until in sorted(snoozed.items(), key=lambda entry: (entry[1], entry[0]))
            if card_id in cards and cards[card_id].status == "active"
        ],
        # For the Waiting list too, where pressing a card brings it back now, as it stands.
        "held": [
            {"id": card.id, "deck": card.deck, "front": _shown(conn, card, None)["front"],
             "asked_at": holds[card.id]["asked_at"]}
            for card in sorted(held, key=lambda card: (holds[card.id]["asked_at"], card.id))
        ],
        "snoozed_decks": [
            {"deck": deck, "until": iso(until)}
            for deck, until in sorted(snoozed_decks.items(), key=lambda entry: (entry[1], entry[0]))
        ],
        "snoozed_tags": [
            {"tag": tag, "until": iso(until)}
            for tag, until in sorted(snoozed_tags.items(), key=lambda entry: (entry[1], entry[0]))
        ],
        "ready": ready,
        "snooze_reads": reads,
        # The steps finished since the last rating, for where Inbox lists the cards after the first; None before any.
        "steps": steps,
        "scheduler": {"name": SCHEDULER, "version": VERSION},
    }


def _page_time(text: str, now: datetime) -> datetime:
    try:
        value = _time(text, "reviewed_at")
    except CardError as error:
        raise store.Invalid(str(error)) from error
    if value > now + CLOCK_SLACK:
        raise store.Invalid("reviewed_at is in the future; check this device's clock")
    return value


def _check_state(state: dict[str, Any], field: str) -> None:
    if state.get("state") not in (0, 1, 2, 3) or not isinstance(state.get("dueAt"), str):
        raise store.Invalid(f"{field} must be an FSRS card with a state and a dueAt")
    try:
        _due(state)
    except CardError as error:
        raise store.Invalid(f"{field}: {error}") from error


def _log(
    conn: sqlite3.Connection, card_id: str, at: str, kind: str, rating: int | None, timing: tuple[int, int] | None,
    before: dict[str, Any] | None, after: dict[str, Any] | None, shown_in: str | None, card_version: int | None,
    answer: str | None,
) -> None:
    conn.execute(
        """INSERT INTO flashcard_reviews (card_id, reviewed_at, kind, rating, reveal_ms, rate_ms, state_before,
               state_after, scheduler, version, shown_in, card_version, answer)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            card_id, at, kind, rating, timing and timing[0], timing and timing[1],
            None if before is None else json.dumps(before), None if after is None else json.dumps(after),
            SCHEDULER, VERSION, shown_in, card_version, answer,
        ),
    )


def _save_state(conn: sqlite3.Connection, card_id: str, state: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO flashcard_states (card_id, card, due, updated_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(card_id) DO UPDATE SET card = excluded.card, due = excluded.due, updated_at = excluded.updated_at""",
        (card_id, json.dumps(state), iso(_due(state)), db.now_iso_ms()),
    )


def _session_item(conn: sqlite3.Connection, item_key: str) -> int:
    row = conn.execute("SELECT id FROM items WHERE key = ?", (item_key,)).fetchone()
    if row is None:
        raise store.Invalid(f"no item {item_key} for the flashcards session, so a change request has nowhere to go")
    return row["id"]


RATINGS = {1: "Again", 2: "Hard", 3: "Good", 4: "Easy"}


def change_request(card: Card, version: int | None, rating: int | None, comment: str) -> str:
    # The version the page showed, which an edit since may have removed from the file.
    shown = f", shown as version {version}" if version is not None and (len(card.versions) > 1 or version > 1) else ""
    rated = "not rated" if rating is None else f"rated {RATINGS[rating]}"
    return f"Flashcard change request for `{card.id}` ({card.path}){shown}, {rated}:\n\n{comment.strip()}"


def _send_change(
    conn: sqlite3.Connection, card: Card, version: int | None, rating: int | None, comment: str, item_id: int,
    checkouts_dir: Path,
) -> int:
    message = store.create_message(conn, "user", change_request(card, version, rating, comment), {"item_id": item_id},
                                   checkouts_dir)
    store.reopen_for_message(conn, item_id)
    return message["id"]


class Review(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"state_before", "comment", "answer"})
    card_id: Annotated[str, Field(pattern=CARD_ID)]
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
    card_id: Annotated[str, Field(pattern=CARD_ID)]
    card_version: Annotated[StrictInt, Field(ge=1)]
    comment: Annotated[str, Field(min_length=1, max_length=4000)]


class EndHold(Body):
    card_id: Annotated[str, Field(pattern=CARD_ID)]


class UndoReview(Body):
    card_id: Annotated[str, Field(pattern=CARD_ID)]
    # The schedule the rating saved, so Undo leaves a rating made since on another page alone.
    state_after: dict[str, Any]
    # Whether the rating confirmed a new card, which Undo takes back.
    looks_good: StrictBool


class Seed(Body):
    card_id: Annotated[str, Field(pattern=CARD_ID)]
    state_after: dict[str, Any]
    reviewed_at: Annotated[str, Field(max_length=40)]


class Drop(Body):
    card_id: Annotated[str, Field(pattern=CARD_ID)]
    dropped: StrictBool


class Status(Body):
    card_id: Annotated[str, Field(pattern=CARD_ID)]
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
    card_id: Annotated[str, Field(pattern=CARD_ID)]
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


class NewToday(Body):
    day: Annotated[str, Field(max_length=40)]
    # Added to the stored count, so a page that read an older count adds its cards rather than setting fewer.
    more: Annotated[StrictInt, Field(ge=0, le=1000)]
    enough: StrictBool


class Settings(Body):
    nullable: ClassVar[frozenset[str]] = frozenset({"paused_until"})
    shift: Annotated[StrictInt, Field(ge=-(len(NOTCHES) - 1), le=len(NOTCHES) - 1)]
    back_to_back: StrictBool
    paused_until: Annotated[str, Field(max_length=40)] | None


def review(
    conn: sqlite3.Connection, deck: Deck, body: Review, checkouts_dir: Path, now: datetime, item_key: str,
) -> tuple[dict[str, Any], int | None]:
    """Record one rating; with looks_good, a new card's rating with no change request, confirm the card's file first. Returns the new state and the change
    request's message id, if any, for delivery once committed."""
    at = _page_time(body.reviewed_at, now)
    _check_state(body.state_after, "state_after")
    item_id = _session_item(conn, item_key) if body.comment is not None else None
    message_id = None
    # The cards repo's commit comes last, so a failed one undoes the review instead of leaving a confirmed card without it.
    with db.transaction(conn):
        # Read under the write lock, so a rating or Drop from another page lands before this or not at all.
        card = deck.card(body.card_id)
        if card.status != "active":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not active")
        if body.answer is not None and body.card_version is None:
            raise store.Invalid("a typed answer needs card_version, the version of the card it answered")
        stored = _stored(conn).get(card.id)
        if stored != body.state_before:
            raise store.Conflict(f"flashcard {card.id} was reviewed elsewhere; it shows again with its new schedule")
        if stored is None and card.confirmed is not None:
            raise store.Conflict(f"flashcard {card.id} still needs its confirmation recorded as its first review")
        if body.looks_good and card.confirmed is not None:
            raise store.Invalid(f"flashcard {card.id} is already confirmed")
        _log(conn, card.id, iso(at), "review", body.rating, (body.reveal_ms, body.rate_ms), body.state_before,
             body.state_after, body.shown_in, body.card_version, body.answer)
        _save_state(conn, card.id, body.state_after)
        db.kv_set(conn, COUNTED_KEY, db.now_iso())
        _clear_woken(conn, card.id)
        if body.state_before is not None:
            # Only Undo of a card's first rating makes it new again, the one state its pass applies to.
            _set_brought_back(conn, card.id, False)
        _end_hold(conn, card.id)
        if body.comment is not None and item_id is not None:
            message_id = _send_change(conn, card, body.card_version, body.rating, body.comment, item_id, checkouts_dir)
        if body.looks_good:
            set_field(deck.repo, card, "confirmed", now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                      f"Confirm {card.id} at its first review in Cockpit")
    return body.state_after, message_id


def send_change(conn: sqlite3.Connection, deck: Deck, body: Change, checkouts_dir: Path, item_key: str) -> int:
    """Send a change request without a rating: the schedule stays as it is, and the card stays out of reviews until an
    edit changes its text, then comes back right after the cards mid-session. Returns the message id, for delivery once committed."""
    if not body.comment.strip():
        raise store.Invalid("a change request needs some text")
    item_id = _session_item(conn, item_key)
    with db.transaction(conn):
        card = deck.card(body.card_id)
        if card.status != "active":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not active")
        conn.execute(
            """INSERT INTO flashcard_change_holds (card_id, card_text, asked_at) VALUES (?, ?, ?)
               ON CONFLICT(card_id) DO UPDATE SET card_text = excluded.card_text, asked_at = excluded.asked_at""",
            (card.id, _text(card), db.now_iso_ms()),
        )
        # The next card waits for the pace, as after a rating.
        db.kv_set(conn, COUNTED_KEY, db.now_iso())
        _clear_woken(conn, card.id)
        return _send_change(conn, card, body.card_version, None, body.comment, item_id, checkouts_dir)


def end_hold(conn: sqlite3.Connection, body: EndHold) -> None:
    """Bring a card waiting for its change back now, as it stands (a row in Waiting)."""
    with db.transaction(conn):
        if conn.execute("DELETE FROM flashcard_change_holds WHERE card_id = ?", (body.card_id,)).rowcount == 0:
            raise store.Conflict(f"flashcard {body.card_id} is no longer waiting for its change")
        _wake_card(conn, body.card_id)
        _set_brought_back(conn, body.card_id, True)


def undo_review(conn: sqlite3.Connection, deck: Deck, body: UndoReview) -> None:
    """Take back a card's newest rating: the schedule before it returns, the rating leaves the log, and a confirmation
    it gave is taken back. A change request sent with it stays sent."""
    with db.transaction(conn):
        card = deck.card(body.card_id)
        if card.status != "active":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not active")
        row = conn.execute(
            """SELECT id, state_before, state_after FROM flashcard_reviews WHERE card_id = ? AND kind = 'review'
               ORDER BY id DESC LIMIT 1""",
            (card.id,),
        ).fetchone()
        stored = _stored(conn).get(card.id)
        if row is None or stored != body.state_after or json.loads(row["state_after"]) != stored:
            raise store.Conflict(f"flashcard {card.id} was rated again since; its newest rating stays")
        # Deleting the row, rather than logging an undo, keeps the version shown next and today's new cards right.
        conn.execute("DELETE FROM flashcard_reviews WHERE id = ?", (row["id"],))
        # The card shows again, ready now and ahead of the backlog, as after Undo of a Drop.
        _wake_card(conn, card.id)
        if row["state_before"] is not None:
            _save_state(conn, card.id, json.loads(row["state_before"]))
        else:
            conn.execute("DELETE FROM flashcard_states WHERE card_id = ?", (card.id,))
        # A confirmed card with no rating would be seeded as reviewed, so a first rating's confirmation always goes.
        if card.confirmed is not None and (body.looks_good or row["state_before"] is None):
            set_field(deck.repo, card, "confirmed", "", f"Undo confirming {card.id} in Cockpit")


def seed(conn: sqlite3.Connection, deck: Deck, body: Seed) -> None:
    """Record a card confirmed before Cockpit reviewed it as its first review, rated Good at its confirmation."""
    _check_state(body.state_after, "state_after")
    with db.transaction(conn):
        # Read under the write lock, so an Undo that takes the confirmation back lands before this or not at all.
        card = deck.card(body.card_id)
        if card.status != "active" or card.confirmed is None:
            raise store.Conflict(f"flashcard {card.id} is not an active confirmed card")
        # The board sends the confirmation at millisecond precision.
        if iso(_time(body.reviewed_at, "reviewed_at")) != iso(card.confirmed):
            raise store.Conflict(f"flashcard {card.id} was confirmed at {iso(card.confirmed)}, not {body.reviewed_at}")
        # Another page recorded it first.
        if card.id in _stored(conn):
            return
        _log(conn, card.id, iso(card.confirmed), "seed", 3, None, None, body.state_after, None, None, None)
        _save_state(conn, card.id, body.state_after)


def drop(conn: sqlite3.Connection, deck: Deck, body: Drop) -> None:
    """Drop an active card (status: dropped, so it leaves reviews and agents don't make it again), or undo that."""
    with db.transaction(conn):
        # Read under the write lock, so a confirmation from another page lands before this or not at all.
        card = deck.card(body.card_id)
        if body.dropped and card.status != "active":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not active")
        if not body.dropped and card.status != "dropped":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not dropped")
        _log(conn, card.id, db.now_iso_ms(), "drop" if body.dropped else "undrop", None, None, None, None, None, None, None)
        if body.dropped:
            db.kv_set(conn, COUNTED_KEY, db.now_iso())
            _clear_woken(conn, card.id)
            _end_hold(conn, card.id)
            set_field(deck.repo, card, "status", "dropped", f"Drop {card.id} in Cockpit")
        else:
            _wake_card(conn, card.id)
            set_field(deck.repo, card, "status", "active", f"Undo dropping {card.id} in Cockpit")


STATUS_WORDS = {"active": "Resume", "suspended": "Pause", "dropped": "Drop"}


def set_status(conn: sqlite3.Connection, deck: Deck, body: Status) -> None:
    """Pause, resume, drop or bring back a card from the Cards page, or undo one of those. Unlike Drop under a card in
    reviews, this leaves the pace and the next card alone: the page is away from reviews."""
    if body.was == body.status:
        raise store.Invalid(f"flashcard {body.card_id} is already {body.status}")
    with db.transaction(conn):
        card = deck.card(body.card_id)
        if card.status != body.was:
            raise store.Conflict(f"flashcard {card.id} is {card.status} now, not {body.was}")
        if "dropped" in (body.was, body.status):
            kind = "drop" if body.status == "dropped" else "undrop"
            _log(conn, card.id, db.now_iso_ms(), kind, None, None, None, None, None, None, None)
        if body.status != "active":
            _clear_woken(conn, card.id)
            _set_brought_back(conn, card.id, False)
            _end_hold(conn, card.id)
        words = "Bring back" if body.was == "dropped" and body.status == "active" else STATUS_WORDS[body.status]
        set_field(deck.repo, card, "status", body.status, f"{words} {card.id} on the Cards page in Cockpit")


def save_less(conn: sqlite3.Connection, cards: dict[str, Card], body: Less) -> dict[str, list[str]]:
    """Set a deck or tag to show less often, or as often as the rest again (FLASH-27)."""
    if body.kind == "deck" and not any(card.deck == body.name for card in cards.values()):
        raise store.NotFound(f"no flashcard deck {body.name}")
    if body.kind == "tag" and not any(under(tag, body.name) for card in cards.values() for tag in card.tags):
        raise store.NotFound(f"no flashcard has the tag {body.name}")
    with db.transaction(conn):
        saved = db.kv_get(conn, LESS_KEY) or {"decks": {}, "tags": {}}
        entries = saved[body.kind + "s"]
        if body.name not in entries or body.at >= entries[body.name]["at"]:
            entries[body.name] = {"less": body.less, "at": body.at}
            db.kv_set(conn, LESS_KEY, saved)
        return less_lists(conn)


def less_lists(conn: sqlite3.Connection) -> dict[str, list[str]]:
    decks, tags = _less(conn)
    return {"decks": sorted(decks), "tags": sorted(tags)}


def card_list(conn: sqlite3.Connection, cards: dict[str, Card], now: datetime, zone: ZoneInfo,
              unlimited: frozenset[str]) -> dict[str, Any]:
    """Every card past its draft, for the Cards page: its plain version, status, schedule and snooze, with the decks and
    tags set to show less often and the deck and tag snoozes."""
    stored = _stored(conn)
    snoozed = _snoozed(conn, now)
    snoozed_decks = _snoozed_decks(conn, now)
    snoozed_tags = _snoozed_tags(conn, now)
    resting = _resting(snoozed, snoozed_decks, snoozed_tags)
    started = _started_today(conn, cards, now, zone, unlimited)
    start = _review_day_start(now, zone)
    listed = []
    for card in sorted(cards.values(), key=lambda card: (card.created, card.id)):
        if card.status == "draft":
            continue
        front, back = card.versions[0]
        until = snoozed.get(card.id)
        listed.append({
            "id": card.id, "deck": card.deck, "status": card.status, "created": iso(card.created),
            "new": card.confirmed is None, "tags": list(card.tags),
            "front": _markdown.render(front), "back": _markdown.render(back),
            "explanation": _markdown.render(card.explanation),
            "state": stored.get(card.id), "snoozed_until": None if until is None else iso(until),
        })
    return {
        "cards": listed,
        "less": less_lists(conn),
        "deck_snoozes": {deck: iso(until) for deck, until in snoozed_decks.items()},
        "tag_snoozes": {tag: iso(until) for tag, until in snoozed_tags.items()},
        # The order in which the limited decks' new cards take the days' slots, for the page to forecast their days.
        "new_order": [card.id for card in _new_order(conn, [
            card for card in cards.values()
            if not resting(card) and card.confirmed is None and card.id not in stored
            and card.deck not in unlimited and card.created <= now], started, _less(conn))],
        "new_per_day": NEW_PER_DAY,
        "unlimited_decks": sorted(unlimited),
        "new_left": _new_left(started, _new_today(conn, now, zone)["today"]),
        "day_ends": [iso(start + timedelta(days=days)) for days in range(1, 8)],
        "now": iso(now),
    }


def _wake_card(conn: sqlite3.Connection, card_id: str) -> None:
    conn.execute("DELETE FROM kv WHERE key = ?", (COUNTED_KEY,))
    db.kv_set(conn, WOKEN_KEY, card_id)


def _clear_woken(conn: sqlite3.Connection, card_id: str) -> None:
    """The card left the queue (rated, sent, dropped or snoozed), so it is no longer the card just woken. A pass past
    today's limit stays with it while it is away, so Undo brings it back as it left (FLASH-19)."""
    conn.execute("DELETE FROM kv WHERE key = ? AND value = ?", (WOKEN_KEY, json.dumps(card_id)))


def _set_brought_back(conn: sqlite3.Connection, card_id: str, brought_back: bool) -> None:
    others = set(db.kv_get(conn, BROUGHT_BACK_KEY) or []) - {card_id}
    db.kv_set(conn, BROUGHT_BACK_KEY, sorted(others | {card_id} if brought_back else others))


def _until(until: str | None, ends: str | None) -> datetime:
    if until is not None and ends is None:
        field, text = "until", until
    elif ends is not None and until is None:
        field, text = "ends", ends
    else:
        raise store.Invalid("Set either until to snooze or ends to bring it back, and leave the other null")
    try:
        return _time(text, field)
    except CardError as error:
        raise store.Invalid(str(error)) from error


def snooze(conn: sqlite3.Connection, deck: Deck, body: Snooze) -> str | None:
    """Keep one card out of reviews until `until`, or bring it back now with None. With the user's words, start
    reading them and return the read's id; any snooze or Undo ends an earlier read of the card."""
    at = _until(body.until, body.ends)
    end = iso(at)
    if body.words is not None and body.until is None:
        raise store.Invalid("words come with a stand-in time to snooze until")
    if body.read_id is not None and body.until is not None:
        raise store.Invalid("read_id names the typed snooze to end, so it comes with until null")
    with db.transaction(conn):
        reads = db.kv_get(conn, READS_KEY) or {}
        entry = reads.pop(body.card_id, None)
        if body.until is None:
            if body.read_id is not None and entry is not None and entry["id"] == body.read_id:
                end = entry["until"]
            if conn.execute(
                "DELETE FROM flashcard_snoozes WHERE card_id = ? AND until = ?", (body.card_id, end),
            ).rowcount == 0:
                raise store.Conflict(f"flashcard {body.card_id} is no longer snoozed until {end}")
            db.kv_set(conn, READS_KEY, reads)
            _wake_card(conn, body.card_id)
            return None
        if at <= datetime.now(UTC):
            raise store.Conflict(f"the snooze ended at {end} before it reached Cockpit")
        card = deck.card(body.card_id)
        if card.status != "active":
            raise store.Conflict(f"flashcard {card.id} is {card.status}, not active")
        conn.execute(
            """INSERT INTO flashcard_snoozes (card_id, until, snoozed_at) VALUES (?, ?, ?)
               ON CONFLICT(card_id) DO UPDATE SET until = excluded.until, snoozed_at = excluded.snoozed_at""",
            (card.id, end, db.now_iso_ms()),
        )
        read_id = None
        if body.words is not None:
            read_id = secrets.token_hex(8)
            reads[card.id] = {"id": read_id, "words": body.words.text, "status": "reading", "until": end,
                              "reason": "", "at": db.now_iso()}
        db.kv_set(conn, READS_KEY, reads)
        # The next card waits for the pace, as after a rating.
        db.kv_set(conn, COUNTED_KEY, db.now_iso())
        _clear_woken(conn, card.id)
        _end_hold(conn, card.id)
        return read_id


def settle_read(conn: sqlite3.Connection, card_id: str, read_id: str, until: datetime | None, reason: str) -> None:
    """Move the card's snooze to the time read from its words, or wake it with the reason when they could not be read.
    A read the user overtook, by snoozing the card again or bringing it back, changes nothing."""
    with db.transaction(conn):
        reads = db.kv_get(conn, READS_KEY) or {}
        entry = reads.get(card_id)
        row = conn.execute("SELECT until FROM flashcard_snoozes WHERE card_id = ?", (card_id,)).fetchone()
        if entry is None or entry["id"] != read_id or row is None or row["until"] != entry["until"]:
            if entry is not None and entry["id"] == read_id:
                reads.pop(card_id)
                db.kv_set(conn, READS_KEY, reads)
            return
        if until is None:
            conn.execute("DELETE FROM flashcard_snoozes WHERE card_id = ?", (card_id,))
            _wake_card(conn, card_id)
            reads[card_id] = entry | {"status": "unread", "reason": reason}
        else:
            conn.execute("UPDATE flashcard_snoozes SET until = ? WHERE card_id = ?", (iso(until), card_id))
            reads[card_id] = entry | {"status": "read", "until": iso(until)}
        db.kv_set(conn, READS_KEY, reads)


def cut_reads(conn: sqlite3.Connection) -> int:
    """Wake the cards whose words a restart left unread, with READ_CUT as the reason. Returns how many."""
    reads = db.kv_get(conn, READS_KEY) or {}
    reading = [(card_id, entry["id"]) for card_id, entry in reads.items() if entry["status"] == "reading"]
    for card_id, read_id in reading:
        settle_read(conn, card_id, read_id, None, READ_CUT)
    return len(reading)


def snooze_tag(conn: sqlite3.Connection, deck: Deck, body: SnoozeTag) -> None:
    """Keep every card with the tag, or a tag beneath it, out of reviews until `until`, or bring them back now with
    None."""
    at = _until(body.until, body.ends)
    end = iso(at)
    with db.transaction(conn):
        if body.until is None:
            if conn.execute(
                "DELETE FROM flashcard_tag_snoozes WHERE tag = ? AND until = ?", (body.tag, end),
            ).rowcount == 0:
                raise store.Conflict(f"flashcard tag {body.tag} is no longer snoozed until {end}")
            conn.execute("DELETE FROM kv WHERE key = ?", (COUNTED_KEY,))
            return
        if at <= datetime.now(UTC):
            raise store.Conflict(f"the snooze ended at {end} before it reached Cockpit")
        cards = deck.cards()
        if not any(under(tag, body.tag) for card in cards.values() for tag in card.tags):
            raise store.NotFound(f"no flashcard has the tag {body.tag}")
        conn.execute(
            """INSERT INTO flashcard_tag_snoozes (tag, until, snoozed_at) VALUES (?, ?, ?)
               ON CONFLICT(tag) DO UPDATE SET until = excluded.until, snoozed_at = excluded.snoozed_at""",
            (body.tag, end, db.now_iso_ms()),
        )
        db.kv_set(conn, COUNTED_KEY, db.now_iso())
        woken = cards.get(db.kv_get(conn, WOKEN_KEY))
        if woken is not None and any(under(tag, body.tag) for tag in woken.tags):
            _clear_woken(conn, woken.id)


def snooze_deck(conn: sqlite3.Connection, deck: Deck, body: SnoozeDeck) -> None:
    """Keep every card of one deck out of reviews until `until`, or bring them back now with None."""
    at = _until(body.until, body.ends)
    end = iso(at)
    with db.transaction(conn):
        if body.until is None:
            if conn.execute(
                "DELETE FROM flashcard_deck_snoozes WHERE deck = ? AND until = ?", (body.deck, end),
            ).rowcount == 0:
                raise store.Conflict(f"flashcard deck {body.deck} is no longer snoozed until {end}")
            # As Undo of a card's snooze: the card that was on screen comes back ready now.
            conn.execute("DELETE FROM kv WHERE key = ?", (COUNTED_KEY,))
            return
        if at <= datetime.now(UTC):
            raise store.Conflict(f"the snooze ended at {end} before it reached Cockpit")
        cards = deck.cards()
        if not any(card.deck == body.deck for card in cards.values()):
            raise store.NotFound(f"no flashcard deck {body.deck}")
        conn.execute(
            """INSERT INTO flashcard_deck_snoozes (deck, until, snoozed_at) VALUES (?, ?, ?)
               ON CONFLICT(deck) DO UPDATE SET until = excluded.until, snoozed_at = excluded.snoozed_at""",
            (body.deck, end, db.now_iso_ms()),
        )
        db.kv_set(conn, COUNTED_KEY, db.now_iso())
        woken = cards.get(db.kv_get(conn, WOKEN_KEY))
        if woken is not None and woken.deck == body.deck:
            _clear_woken(conn, woken.id)


def answers(conn: sqlite3.Connection, cards: dict[str, Card], since: date) -> list[dict[str, Any]]:
    """The reviews since `since` (UTC, inclusive) with a typed answer, oldest first, each beside the card's current
    Markdown for the version it showed, for a check of the cards (FLASH-18).

    `shown_at` is when the card came on screen. The page shows an agent's edit to the card on screen at its next
    redraw; a redraw from a poll waits while the answer box has focus. So when the card's file changed between `shown_at` and
    `reviewed_at`, the user may have typed against either text. After an Undo the card's time away does not count, and a
    card whose typed answer was kept while it was off screen, after a refusal or another card picked from Inbox, counts
    from its new showing, so `shown_at` can be later than when the user started typing."""
    rows = conn.execute(
        """SELECT id, reviewed_at, reveal_ms, rate_ms, card_id, rating, card_version, answer FROM flashcard_reviews
           WHERE answer IS NOT NULL AND reviewed_at >= ? ORDER BY reviewed_at, id""",
        (f"{since.isoformat()}T00:00:00.000Z",),
    ).fetchall()
    found = []
    for row in rows:
        card = cards.get(row["card_id"])
        # review() refuses an answer without its version.
        number = row["card_version"]
        shown = card.versions[number - 1] if card is not None and number <= len(card.versions) else None
        shown_at = _time(row["reviewed_at"], "reviewed_at") - timedelta(milliseconds=row["reveal_ms"] + row["rate_ms"])
        found.append({
            "id": row["id"], "shown_at": iso(shown_at), "reviewed_at": row["reviewed_at"], "card_id": row["card_id"],
            "deck": card and card.deck, "path": card and card.path, "rating": row["rating"],
            "card_version": row["card_version"], "answer": row["answer"],
            "front": shown and shown[0], "back": shown and shown[1],
            "explanation": card.explanation if shown is not None else None,
            "status": card and card.status,
        })
    return found


def save_settings(conn: sqlite3.Connection, body: Settings) -> dict[str, Any]:
    if body.paused_until is not None:
        try:
            _time(body.paused_until, "paused_until")
        except CardError as error:
            raise store.Invalid(str(error)) from error
    chosen = {"shift": body.shift, "paused_until": body.paused_until, "back_to_back": body.back_to_back}
    with db.transaction(conn):
        db.kv_set(conn, SETTINGS_KEY, chosen)
    return chosen


def save_new_today(conn: sqlite3.Connection, cards: dict[str, Card], unlimited: frozenset[str], body: NewToday,
                   now: datetime, zone: ZoneInfo) -> dict[str, Any]:
    day = iso(_review_day_start(now, zone))
    if body.day != day:
        raise store.Invalid("that review day is over; the new day starts with its own new cards")
    with db.transaction(conn):
        # Brought-back cards rated past the limit count as started, so the cards taken count from whichever is higher.
        started = len(_started_today(conn, cards, now, zone, unlimited))
        today = max(_new_today(conn, now, zone)["today"], started) + body.more
        chosen = {"day": day, "today": today, "enough": body.enough}
        db.kv_set(conn, NEW_TODAY_KEY, chosen)
    return chosen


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
    deck = Deck(setup.cards)
    user = [Depends(context.user_only)]
    conn = db.connect(context.db_path)
    try:
        create_tables(conn)
        cut = cut_reads(conn)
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
            settle_read(conn, card_id, read_id, until, reason)
        finally:
            conn.close()

    def register(app: FastAPI) -> None:
        @app.post("/api/flashcards/review", dependencies=user)
        def post_review(body: Review, conn: Conn) -> dict[str, Any]:
            state, message_id = review(conn, deck, body, context.checkouts_dir, datetime.now(UTC), setup.change_item)
            if message_id is not None:
                context.deliver(message_id)
            return {"state": state}

        @app.post("/api/flashcards/change", dependencies=user)
        def post_change(body: Change, conn: Conn) -> dict[str, bool]:
            context.deliver(send_change(conn, deck, body, context.checkouts_dir, setup.change_item))
            return {"ok": True}

        @app.post("/api/flashcards/end-hold", dependencies=user)
        def post_end_hold(body: EndHold, conn: Conn) -> dict[str, bool]:
            end_hold(conn, body)
            return {"ok": True}

        @app.post("/api/flashcards/undo-review", dependencies=user)
        def post_undo_review(body: UndoReview, conn: Conn) -> dict[str, bool]:
            undo_review(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/seed", dependencies=user)
        def post_seed(body: Seed, conn: Conn) -> dict[str, bool]:
            seed(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/drop", dependencies=user)
        def post_drop(body: Drop, conn: Conn) -> dict[str, bool]:
            drop(conn, deck, body)
            return {"ok": True}

        @app.post("/api/flashcards/snooze", dependencies=user)
        def post_snooze(body: Snooze, background: BackgroundTasks, conn: Conn) -> dict[str, str | None]:
            started = datetime.now(UTC)
            read_id = snooze(conn, deck, body)
            if read_id is not None and body.words is not None:
                background.add_task(read_words, body.card_id, read_id, body.words, started)
            # The page that sent the words knows its read by this id in the board's snooze_reads.
            return {"read_id": read_id}

        @app.post("/api/flashcards/snooze-deck", dependencies=user)
        def post_snooze_deck(body: SnoozeDeck, conn: Conn) -> dict[str, bool]:
            snooze_deck(conn, deck, body)
            return {"ok": True}

        @app.get("/api/flashcards/answers")
        def get_answers(conn: Conn, since: Annotated[date, Query()]) -> list[dict[str, Any]]:
            return answers(conn, deck.cards(), since)

        @app.post("/api/flashcards/snooze-tag", dependencies=user)
        def post_snooze_tag(body: SnoozeTag, conn: Conn) -> dict[str, bool]:
            snooze_tag(conn, deck, body)
            return {"ok": True}

        @app.get("/cards")
        def cards_page(request: Request) -> HTMLResponse:
            return context.scoped_page(request, context.framed_page("cards.html"))

        @app.get("/api/flashcards/cards", dependencies=user)
        def get_cards(conn: Conn) -> dict[str, Any]:
            return card_list(conn, deck.cards(), datetime.now(UTC), config.setup().timezone,
                             setup.unlimited_decks)

        @app.post("/api/flashcards/status", dependencies=user)
        def post_status(body: Status, conn: Conn) -> dict[str, bool]:
            set_status(conn, deck, body)
            return {"ok": True}

        @app.put("/api/flashcards/less", dependencies=user)
        def put_less(body: Less, conn: Conn) -> dict[str, list[str]]:
            return save_less(conn, deck.cards(), body)

        @app.post("/api/flashcards/new-today", dependencies=user)
        def post_new_today(body: NewToday, conn: Conn) -> dict[str, Any]:
            return save_new_today(conn, deck.cards(), setup.unlimited_decks, body, datetime.now(UTC),
                                  config.setup().timezone)

        @app.put("/api/flashcards/settings", dependencies=user)
        def put_settings(body: Settings, conn: Conn) -> dict[str, Any]:
            return save_settings(conn, body)

    def state(now: datetime, is_user: bool) -> dict[str, Any]:
        if not is_user:
            return {}
        conn = db.connect(context.db_path)
        try:
            return {"flashcards": board(conn, deck.cards(), now, config.setup().timezone, setup.unlimited_decks)}
        finally:
            conn.close()

    return Part(register=register, page_tags={"index.html": TAGS}, state=state,
                first_scripts=("flashcards-first.js",))
