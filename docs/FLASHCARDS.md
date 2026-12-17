# Flashcards

Cockpit can ask flashcards between steps in Next up and list them on a Cards page (`/cards`). The SPEC's Flashcards
section (FLASH rows) describes how they behave. The feature is off unless the setup file has a `[flashcards]` table.

## Setup

```toml
[flashcards]
cards = "~/flashcards"
unlimited_decks = ["history"]
change_item = "todo-12"
```

All three keys are required:

- `cards` is the folder holding the cards, an absolute path or one starting with `~/`. It must be the top folder
  of a git checkout, where Cockpit commits on `main` (below), and it must exist when Cockpit starts: with the table
  present and the folder missing or outside a checkout's top, Cockpit stops at start and names the folder.
- `unlimited_decks` lists the decks whose new cards come without the daily limit of 100 new cards. Use `[]` to give
  every deck the limit.
- `change_item` is the key of the item that takes "Ask for a change" comments. Each comment arrives on that item as a
  message naming the card's id, file, version and rating, or "not rated" for a comment sent with Send, and reopens
  the item, so the agent working on it can edit the card. With no item of that key, a comment is refused, with or
  without a rating. A card sent with Send stays out of reviews, listed in Waiting as Editing, until an edit changes
  its fronts, backs, explanation or tags. Once its text changes, the card becomes available immediately. Short-term
  cards (those mid-session) come first, followed by edited cards in the order their changes were requested, then
  ordinary due cards. A card explicitly brought back keeps first place.

To turn flashcards off, remove the table and restart Cockpit; the database keeps their history for when the table
comes back. Builds from before flashcards were optional refuse a `[flashcards]` table, so remove it before going back
to such a build.

The weekly check of typed answers (SPEC FLASH-18) is a scheduled prompt you add with `cockpit schedule put`, asking an
agent to run `cockpit flashcards answers --since YYYY-MM-DD`, with the first day of the week it checks, and fix the cards the answers show wrong. It is a schedule of its
own: turning flashcards off leaves it running, so pause it or remove it with `cockpit schedule remove NAME`.

Cockpit keeps the reviews, schedules, snoozes and settings in its own database, by card id, so editing a card's file
keeps its history. The schedule is FSRS (the ts-fsrs scheduler) and every review is logged.

## Card files

Each card is one Markdown file at `cards/<deck>/<id>.md` inside the cards folder. Cockpit reads every such file again
once it changes; a file it cannot read is left out of reviews, and the log names the file and why. A card id must be
unique across all decks: when two or more files use the same id, every one of them is left out of reviews, ratings
for that id are refused, and the log names the id and each file once. Rename or remove the extra copies and the card
comes back with its stored history.

```markdown
---
id: roman-calendar-start
deck: history
type: basic
tags: [history::rome::calendar, needs::text]
status: active
created: 2026-11-02T09:30:00Z
confirmed:
---

## Front

In which month did the early **Roman calendar** start the year?

## Back

**March**

## Front 2

Which month opened the year in Rome's oldest calendar?

## Back 2

**March**, which is why September is named after the number seven.

## Explanation

The old calendar had ten months from March to December; January and February were added later.
```

### Front matter

The front matter sits between two `---` lines at the top of the file, one `key: value` per line. Cockpit reads these
keys and ignores any others, so a file may carry more, such as a source or related cards:

| Key | Meaning |
| --- | --- |
| `id` | Required. Lowercase letters, digits and dashes, starting with a letter or digit, at most 120 characters, equal to the file name and unique across all decks. Reviews hang on it, so it stays fixed. |
| `deck` | Required. The name of the folder the file is in. Decks show by name: `us-history` shows as US history. |
| `type` | Required. `basic`, a question and its answer; Cockpit refuses other types. |
| `status` | Required. `draft` while the card is being written (not shown anywhere), `active` once it joins reviews, `suspended` when paused, `dropped` when turned down. Only `active` cards are scheduled. |
| `created` | Required. When the card was first written, as an ISO time with a time zone. New cards show oldest first. |
| `confirmed` | Required, may be empty. When the user checked the card and said it is good, as an ISO time with a time zone. An `active` card with an empty `confirmed` is new: it is marked as new, and rating it without a change request confirms it. |
| `tags` | Optional. A list in brackets of hierarchical tags such as `history::rome::calendar`. Snoozing a tag, or setting it to show less often, covers the tags below it. A card takes its turns in Next up with its first tag that does not start with `needs::`; `needs::` tags say what a review needs, and Snooze a tag leaves them out. |

Cockpit writes to the files itself for a few presses: rating a new card without a change request fills `confirmed`,
and Drop, Pause, Resume and Bring back set `status`. Each rewrites that one line and commits only that file on `main`.
A press is refused while the checkout is on another branch or the card's file has changes not yet committed.

### Sections

`## Front` and `## Back` are required and must have text. `## Explanation` is optional and shows after the answer.

A card can ask the same thing in other words: after the plain Front and Back, which are version 1, add
`## Front 2` and `## Back 2`, `## Front 3` and `## Back 3` and on. Every version needs both sides, and the numbers
run without gaps. The versions are one card with one schedule; each rating moves the card to its next version, and
the review log records the version shown. The Explanation is shared by every version.

The sections are Markdown (CommonMark with tables). HTML and images are not shown. Use **bold** for the words the eye
should land on, and keep Front and Back short, with the reasoning in the Explanation.
