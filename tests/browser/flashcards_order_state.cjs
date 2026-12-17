// After a rating made on the page, the next card, mid-session or not, waits for the pace, as Inbox's rows say (SPEC
// FLASH-17). A step finishing on the page moves no card row in Inbox, and the rows keep their keys while the
// board reorders its cards or a newly due card takes the place of another.
// Runs without a browser: node tests/browser/flashcards_order_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const file = path.resolve(__dirname, "../../src/cockpit/static/flashcards.js");
const text = fs.readFileSync(file, "utf8");
function part(from, to) {
  const start = text.indexOf(from), end = text.indexOf(to, start + from.length);
  assert.ok(start >= 0 && end > start, `flashcards.js: missing boundary ${from}`);
  return text.slice(start, end);
}

const now = Date.parse("2026-12-07T20:13:05Z");
const holding = new Set();
const context = vm.createContext({
  console, ui: { clockOffset: now - Date.now(), state: null, cardAsked: null },
  stepHoldsNext: (step) => Boolean(step && holding.has(step.id)),
});
vm.runInContext(`
  const NOTCHES = [5, 3, 2, 1];
  ${part("  const SHORT_TERM_MS", "  // Z snoozes")}
  const settled = new Map(), heldDecks = new Map(), heldTags = new Map();
  let chosen = null;
  const under = (tag, held) => tag === held || tag.startsWith(held + "::");
  const serverNow = () => new Date(Date.now() + ui.clockOffset);
  ${part("  const open = (card)", "  // What was typed on a card that left Next up")}
  ${part("  function shortTerm(card, now)", "  function pausedUntil(board, now)")}
  ${part("  // How many finished steps bring a card up", "  // The card that comes up before `first`")}
  ${part("  function comesNow(", "  // The card Next up shows in place of")}
  ${part("  function pausedUntil(", "  // Seed:")}
  let scheduler = {}, picked = null, line = { ids: [], keys: [], next: 0 }, above = { step: null, rows: 0 };
  let onScreen = null, shown = null;
  const MARK = "", svg = (markup) => markup, forgetSaved = () => {}, stillShown = () => onScreen, upNext = () => null;
  const cardComing = () => false;
  ${part("  function inboxCards(", "  // Shows card `id` in Next up now")}
  this.t = { settled, comesNow, dueCards, inboxCards,
    // byItself: the card came up without a click on its row, which the click may have come after.
    show: (card, row, byItself = row === null) => {
      onScreen = card;
      shown = card && { card, byItself };
      picked = card && row !== null ? { id: card.id, row } : null;
    } };
`, context);
const { settled, comesNow, dueCards, inboxCards, show } = context.t;

const minutesAgo = (minutes) => new Date(now - minutes * 60e3).toISOString();
const card = (id, state) => ({ id, deck: "us-history", tags: [], state });
const learning = card("legion", { state: 1, lastReviewAt: minutesAgo(3), dueAt: minutesAgo(1) });
const review = card("dictator", { state: 2, lastReviewAt: minutesAgo(3 * 24 * 60) });
const lastNight = card("atrium", { state: 3, lastReviewAt: minutesAgo(14 * 60) });
const step = { id: 784, item_id: 5 };
const state = (cards, extra = {}) => ({
  queue: [step], ready_next: [],
  flashcards: {
    cards, ready: true, steps: 0, base: 3, shift: 0, paused_until: null, back_to_back: false,
    ...extra,
  },
});
context.ui.state = state([]);

// The page counts the pace's steps itself, from the board's count and the steps finishing here. A card mid-session waits
// for the pace like any other, so Fewer holds right after cards back to back.
assert.equal(comesNow(step, state([learning, review], { steps: 3 })), true, "no rating here, the pace reached: a card comes");
assert.equal(comesNow(step, state([learning, review])), false,
  "no rating here, short of the pace: a card mid-session waits too");
assert.equal(comesNow(step, state([learning], { steps: null })), true, "no rating counted yet: a card comes");
assert.equal(comesNow(null, state([review])), true, "no step in the queue: a card comes");
assert.equal(comesNow(step, state([learning], { back_to_back: true })), true, "back to back: a card comes at once");
settled.set("aqueduct", null);
assert.equal(comesNow(step, state([learning, review], { steps: 3 })), false,
  "rated here: the count starts again, so the pace's steps come first, also before a card mid-session");
assert.equal(comesNow(step, state([learning], { back_to_back: true })), true, "rated here, back to back: a card comes at once");
// A step finished on the page before the rating may predate it: with a card rated here, it does not bring a card.
context.ui.state = { ...state([review]), queue: [{ id: 783, item_id: 4 }, step] };
assert.equal(comesNow(step, state([review], { steps: 0, base: 1 })), false,
  "a step finished before a rating saved here does not count toward the next card");
context.ui.state = state([]);
// Two presses still saving both count toward the pace, as Cockpit counts each step it saves.
settled.clear();
const next = { id: 785, item_id: 6 };
context.ui.state = { ...state([review]), queue: [{ id: 782, item_id: 3 }, { id: 783, item_id: 4 }, next] };
assert.equal(comesNow(next, { ...state([review], { ready: false, steps: 0, base: 2 }), queue: [next] }), true,
  "two steps finishing here reach a pace of 2");
assert.equal(comesNow(next, { ...state([review], { ready: false, steps: 0, base: 3 }), queue: [next] }), false,
  "two steps finishing here fall short of a pace of 3");
context.ui.state = state([]);

// A card mid-session that came due after Cockpit sent the board joins the due cards between two reads of the state
//, and comes up once the pace's steps are done.
const secondsFromNow = (seconds) => new Date(now + seconds * 1000).toISOString();
const coming = (id, seconds) => card(id, { state: 1, lastReviewAt: minutesAgo(5), dueAt: secondsFromNow(seconds) });
assert.deepEqual(
  Array.from(dueCards({ cards: [learning, review], coming: [coming("rostra", -2), coming("gladiator", 30)] }, new Date(now)), (one) => one.id),
  ["legion", "rostra", "dictator"], "a card that came due follows the cards mid-session, and one not due stays out");
const italian = { ...coming("es-few-days", -2), deck: "italian" };
assert.deepEqual(
  Array.from(dueCards({ cards: [learning, review], coming: [italian] }, new Date(now)),
    (one) => one.id),
  ["legion", "es-few-days", "dictator"], "a card that came due goes among the cards mid-session by due time");
// Cockpit sends an edited card after the cards mid-session (FLASH-5), so a card that came due goes before it, as in
// Cockpit's next board.
const edited = card("forum", { state: 2, lastReviewAt: minutesAgo(4 * 24 * 60), dueAt: minutesAgo(24 * 60) });
assert.deepEqual(
  Array.from(dueCards({ cards: [learning, edited, review], coming: [coming("rostra", -2)] }, new Date(now)),
    (one) => one.id),
  ["legion", "rostra", "forum", "dictator"], "a card that came due goes before an edited card, as Cockpit orders them");
const wokenCard = card("basilica", { state: 1, lastReviewAt: minutesAgo(3), dueAt: minutesAgo(2) });
assert.deepEqual(
  Array.from(dueCards({ cards: [wokenCard, learning, review], coming: [italian],
    woken: "basilica" }, new Date(now)), (one) => one.id),
  ["basilica", "legion", "es-few-days", "dictator"], "the card brought back from Waiting stays first");
assert.deepEqual(
  Array.from(dueCards({ cards: [review], coming: [italian], woken: "dictator" },
    new Date(now)), (one) => one.id),
  ["dictator", "es-few-days"], "a card brought back stays first also when the board lists none mid-session");
const expired = card("softmax", { state: 1, lastReviewAt: minutesAgo(2 * 60), dueAt: secondsFromNow(-2) });
assert.deepEqual(
  Array.from(dueCards({ cards: [review], coming: [expired] }, new Date(now)), (one) => one.id),
  ["dictator"], "a saved board's card past the mid-session hour stays out, as Cockpit lists it with the other cards");
assert.equal(dueCards({ cards: [review] }, new Date(now)).length, 1, "a board saved before `coming` lists its cards");

// A Send still saving counts toward the pace at once, so the card rows keep their places among the steps.
const second = { id: 786, item_id: 7 };
const due = (cards) => ({ ...state(cards, { ready: false, steps: 1, base: 3, due: cards.length }), queue: [next, second] });
const rows = (read) => inboxCards(read, read.queue[0]).cards.map((row) => `${row.key}:${row.after}`);
context.ui.state = due([review, lastNight]);
assert.deepEqual(rows(due([review, lastNight])), ["0:2", "1:5"], "before the Send: the first card row after 2 steps");
context.ui.state = { ...due([review, lastNight]), queue: [step, next, second] };
assert.deepEqual(rows(due([review, lastNight])), ["0:1", "1:4"],
  "the Send still saving: the rows stay after the same steps, now one fewer before each");
context.ui.state = due([lastNight, review]);
assert.deepEqual(rows(due([lastNight, review])), ["0:2", "1:5"], "the board reorders its cards: no row changes its key");
assert.deepEqual(rows(due([lastNight])), ["0:2"], "a card leaves: the row behind it moves up");
assert.deepEqual(inboxCards(due([lastNight]), next).cards.map((row) => row.title), ["Flashcard"], "rows are named Flashcard");
// A newly due card takes the row of a card that left the line, so no row moves and a picked lower row keeps its key,
// which J/K and Tab focus follow; a card rated here takes its row along.
const keys = (read) => inboxCards(read, read.queue[0]).cards.map((row) => row.key);
const [gladiator, aqueduct, rostra] = ["gladiator", "aqueduct", "rostra"].map((id) => card(id, review.state));
assert.deepEqual(keys(due([review, lastNight, gladiator])), [0, 2, 3], "two more cards due: two new rows at the end");
assert.deepEqual(keys(due([aqueduct, lastNight, gladiator])), [0, 2, 3], "a newly due card in place of another moves no row");
settled.set("atrium", null);
assert.deepEqual(keys(due([aqueduct, lastNight, gladiator, rostra])), [0, 3, 4],
  "a card rated here takes its row along, and the next card takes a new row at the end");
settled.clear();
// A short-term card that comes due while the user is on the queue's first step: Next up keeps that step, so the card's
// row goes below it, where the card will come, and never above it. Picking a card row moves no row; once
// the picked card is rated, the next card waits for the pace.
const soon = (read) => inboxCards(read, read.queue[0]).cards.map((row) => row.after);
const waiting = (steps) => ({ ...state([review], { ready: false, steps: steps + 2, base: 3 }), queue: [next, second] });
const midway = { ...state([learning, review], { steps: 3, base: 3 }), queue: [next, second] };
context.ui.state = midway;
assert.deepEqual(soon(midway), [0, 3], "no step held: the card mid-session comes before the first step");
holding.add(next.id);
assert.deepEqual(soon(midway), [0, 3], "a card row above the step when the user takes it stays above it");
holding.clear();
soon(waiting(0));
holding.add(next.id);
assert.deepEqual(soon(waiting(0)), [1], "the first step held, one step short of the pace: the card comes after it");
assert.deepEqual(soon(midway), [1, 4], "a card that comes due while the user is on the first step comes right after it");
context.ui.cardAsked = "legion";
assert.deepEqual(soon(midway), [1, 4], "picking the card row below the held step, or Forward back to that card, leaves it below the step");
const another = card("gladiator", { state: 1, lastReviewAt: minutesAgo(3), dueAt: minutesAgo(1) });
const rated = { ...state([another, review], { ready: false, steps: 0, base: 3 }), queue: [next, second] };
context.ui.state = rated;
settled.set("legion", null);
assert.deepEqual(soon(rated), [3, 6], "the picked card rated: the next card mid-session waits for the pace like any other");
settled.delete("legion");
context.ui.state = midway;
context.ui.cardAsked = null;
assert.deepEqual(soon(midway), [1, 4], "back on the step, the rows are where they were");
holding.clear();
// A card rated Again that comes due while another card shows goes ahead of it in the board's order. The card on screen
// keeps the first row, where Next up shows it, and the card that came due takes the next row; a row the user picked keeps
// standing for the card.
const onScreen = card("dictator", review.state);
const cameDue = { ...state([learning, onScreen, lastNight], { steps: 3, base: 3 }), queue: [next, second] };
const picked = (read) => inboxCards(read, read.queue[0]).cards.filter((row) => row.next).map((row) => row.row);
context.ui.state = cameDue;
show(onScreen, null);
assert.deepEqual(picked(cameDue), [0], "the card on screen stays on the first row when a card rated Again comes due");
assert.deepEqual(soon(cameDue), [0, 3, 6], "the card that came due takes the next row, a pace after the one on screen");
const slower = { ...state([learning, onScreen, lastNight], { steps: 1, base: 3 }), queue: [next, second] };
context.ui.state = slower;
assert.deepEqual(soon(slower), [0, 3, 6], "Fewer while a card shows: its row stays first, where Next up keeps it");
show(onScreen, 0, true);
assert.deepEqual(soon(slower), [0, 3, 6], "a click on the top row of a card that came up by itself moves no row after Fewer");
show(onScreen, 0);
assert.deepEqual(soon(slower), [2, 5, 8], "Fewer while a card a row brought up shows: its row keeps the place the pace gives it");
show(onScreen, null);
context.ui.state = cameDue;
show(onScreen, 0);
assert.deepEqual(soon(cameDue), [0, 3, 6], "a click on the first row, which shows the card on screen, moves no row");
show(onScreen, 1);
assert.deepEqual(picked(cameDue), [1], "a card picked from the second row stays on that row");
show(null, null);
context.ui.state = state([]);
console.log("flashcards_order_state: ok");
