"""`cockpit flashcards`: the answers the user typed on flashcards before their answer showed (SPEC FLASH-18), each beside
the card's current Markdown, so an agent checking the cards can correct or improve them (flashcards.py).

It imports nothing of the app, so the CLI stays quick to start.
"""

from __future__ import annotations

import argparse
import datetime
import urllib.parse
from collections.abc import Callable
from typing import Any

from cockpit.parts import Command


def _day(value: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("a day is YYYY-MM-DD, such as 2026-12-01") from error


def _add_parser(commands: Any, agent: argparse.ArgumentParser, help_user: str) -> None:
    parser = commands.add_parser("flashcards", help=f"{help_user}'s flashcard reviews")
    actions = parser.add_subparsers(dest="action", required=True)
    listed = actions.add_parser(
        "answers",
        help="the typed answers since a day, oldest first, as JSON, each with the card's current Markdown and when the "
             "card came on screen",
    )
    listed.add_argument("--since", metavar="YYYY-MM-DD", required=True, type=_day, help="the first day, in UTC")


def _run(args: argparse.Namespace, call: Callable[[str, str, Any, str | None], Any]) -> Any:
    return call("GET", "/api/flashcards/answers?" + urllib.parse.urlencode({"since": args.since.isoformat()}), None, None)


COMMAND = Command(name="flashcards", add_parser=_add_parser, run=_run)
