"""The keyboard fixture (serve_keyboard.py) with the flashcards part, reading a cards repo of made-up cards that it
makes in the work folder. Its US history deck takes new cards without the daily limit, as a setup's unlimited_decks
lets one. Change requests go to the fixture's Alpha task, whose session is a fake. A typed snooze time is read by a
stand-in for Claude: "in N minutes" after 2 seconds, other words name no time.

With "more" after the work folder, the cards are instead twelve new Spanish cards, one new card a day, for the question
asked once the day's new cards are done (flashcards_more.cjs). With "long", the three cards come after a card whose back is
long enough to scroll the page (flashcard_long_top.cjs).

It stops within a second of the test that started it ending (parent_watch.py).
"""

from __future__ import annotations

import dataclasses
import functools
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "browser"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import serve_keyboard

from cockpit import config, flashcards, flashcards_part, parts, snooze_words

CARDS = {
    "calendar-years": ("2026-11-05T09:00:00Z", "", "us::founding::calendar", (
        "Why does the calendar of the early **United States** start the year in January?",
        "The colonies followed Britain, which moved its new year from March to January in 1752, with the Gregorian "
        "calendar.",
        "Until then the legal year in Britain began on 25 March.",
    )),
    "senate-size": ("2026-11-25T09:00:00Z", "", "us::congress::senate", (
        "Why does each state send **two** senators, whatever its size?",
        "The Connecticut Compromise of 1787 gave the states equal seats in the Senate and seats by population in "
        "the House.",
        "",
    )),
    "seats-in-house": ("2026-11-10T09:00:00Z", "2026-11-11T09:00:00Z", "us::congress::house", (
        "What sets the number of seats in the House?",
        "`435` by law since 1911, shared out by population after each census.",
        "",
    )),
}


LONG = {
    "amendment-steps": ("2026-11-01T09:00:00Z", "", "us::constitution::amendments", (
        "Why is the Constitution hard to amend?",
        "\n\n".join(f"Point {n}: an amendment needs two thirds of both houses of Congress to propose it, and three "
                     "quarters of the states to ratify it." for n in range(1, 13)),
        "",
    )),
}


SPANISH = {f"es-{at:02}": (f"2026-12-01T09:{at:02}:00Z", "", "spanish::verbs",
                           (f"Vamos a las **{at + 1}**.", f"We go at {at + 1}.", ""))
           for at in range(12)}


def card_file(deck: str, card_id: str, created: str, confirmed: str, tag: str, front: str, back: str, why: str) -> str:
    explanation = f"\n## Explanation\n\n{why}\n" if why else ""
    return (f"---\nid: {card_id}\ndeck: {deck}\ntype: basic\ntags: [{tag}]\nstatus: active\n"
            f"created: {created}\n"
            f"confirmed: {confirmed}\nrelated: []\n---\n\n## Front\n\n{front}\n\n## Back\n\n{back}\n{explanation}")


def make_repo(repo: Path, deck: str, cards: dict) -> None:
    folder = repo / "cards" / deck
    folder.mkdir(parents=True)
    for card_id, (created, confirmed, tag, text) in cards.items():
        (folder / f"{card_id}.md").write_text(card_file(deck, card_id, created, confirmed, tag, *text), encoding="utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "Cards"]):
        subprocess.run(["git", *args], cwd=repo, check=True)


def fake_snooze_read(text: str, zone, now: datetime, events: list) -> datetime:
    time.sleep(2)
    words = text.split()
    if len(words) == 3 and words[0] == "in" and words[1].isdigit() and words[2] == "minutes":
        return now + timedelta(minutes=int(words[1]))
    raise snooze_words.Unread("no such event in the calendar")


def main(work: Path, cards: list[str]) -> None:
    repo = work / "cards-repo"
    if cards == ["more"]:
        make_repo(repo, "spanish", SPANISH)
        flashcards.NEW_PER_DAY = 1
    elif cards == ["long"]:
        make_repo(repo, "us-history", {**LONG, **CARDS})
    elif cards == []:
        make_repo(repo, "us-history", CARDS)
    else:
        raise SystemExit(f"serve_flashcards.py: unknown cards {cards}")
    read = config.read_setup(config.SETUP_PATH, parts.setup_tables())
    chosen = config.FlashcardsSetup(cards=repo, unlimited_decks=frozenset({"us-history"}), change_item="note:keyboard-0")
    config.setup = functools.cache(lambda: dataclasses.replace(read, flashcards=chosen))
    snooze_words.read = fake_snooze_read
    serve_keyboard.parts_fixture = lambda: [flashcards_part.part]
    serve_keyboard.main(work)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2:])
