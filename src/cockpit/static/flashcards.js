"use strict";

// The user's flashcards between the steps on the main page (flashcards.py, SPEC FLASH). The board in the state says which
// cards are due and whether one is ready; sidebar.js asks `nextCard` before it draws the queue's first step, and shows
// the card it returns in Next up instead. FSRS-7 (fsrs.js) schedules each rating here, and Cockpit keeps the result.
(() => {
  const NOTCHES = [5, 3, 2, 1];
  const RATINGS = [[1, "Again"], [2, "Hard"], [3, "Good"], [4, "Easy"]];
  const SHORT_TERM_MS = 3600 * 1000;
  // Z snoozes the card on screen as long as it snoozes a step in Next up (app.js SNOOZE_KEY_HOURS).
  const SNOOZE_KEY_MS = 2 * 3600 * 1000;
  const MARK = `<svg class="icon fc-mark" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4.5" width="10" height="9" rx="1.5"/><path d="M4.5 2.5h8a1.5 1.5 0 0 1 1.5 1.5v7"/></svg>`;
  const BIN = `<svg class="icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5"/></svg>`;
  const TAG = `<svg class="icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 3.5v4l6 6 5-5-6-6h-4a1 1 0 0 0-1 1z"/><circle cx="5.5" cy="5.5" r=".9" fill="currentColor" stroke="none"/></svg>`;

  // A press on Next up's card redraws it at once (renderAfterPress). Text selected on the card would hold that redraw
  // until the selection ends, and the browser keeps a selection through a button press, so the card stayed with its
  // press already saved. The redraw replaces those words anyway, so the press drops a selection that touches the card.
  function redrawCard() {
    const selection = window.getSelection();
    const card = document.querySelector("#next .fc, #next .fc-more");
    if (!selection.isCollapsed && card && selection.getRangeAt(0).intersectsNode(card)) selection.removeAllRanges();
    renderAfterPress();
  }

  // The card on screen: { card, shownIn, el, shownAt, revealedAt, asking, answer, behind, leftAt }.
  let shown = null;
  // Cards rated or dropped here, by id: hidden until a state asked for after Cockpit saved the change.
  const settled = new Map();
  // Decks and tags snoozed here, by name, hidden the same way.
  const heldDecks = new Map();
  const heldTags = new Map();
  // The tag of a card the user can answer only with a microphone (flashcards.py), held while a No mic hold runs.
  const MIC_TAG = "needs::audio-in";
  // Whether `tag` is `held` or a tag beneath it, as on Cockpit (flashcards.py `under`).
  const under = (tag, held) => tag === held || tag.startsWith(`${held}::`);
  // A board saved on the device before cards had tags lists none.
  const open = (card) => !settled.has(card.id) && !heldDecks.has(card.deck)
    && !(card.tags || []).some((tag) => [...heldTags.keys()].some((held) => under(tag, held)));
  // What was typed on a card that left Next up unrated, by card id: its change request, its answer and the schedule
  // they were written for. They come back when the card shows again with that schedule; a rating since, here or on
  // another page, ends the review they belonged to, unless it is undone.
  const drafts = new Map();
  // Snoozes and wakes made here, by card id, deck name or tag. Waiting shows them until a state asked after their save.
  const snoozes = new Map();
  const deckSnoozes = new Map();
  const tagSnoozes = new Map();
  // Cards sent for a change here without a rating, by id, and their wakes from Waiting, shown the same way: Cockpit keeps
  // such a card out of reviews until an edit changes it.
  const holds = new Map();
  // Cards this page snoozed in the user's words, by id: the card, the words, the card as it left Next up and the id
  // Cockpit gave the read once it took the snooze, so the page tells the outcome of its own read once (`noticeReads`, as
  // app.js `noticeSnoozeReads` for a step).
  const wordReads = new Map();
  // A card brought back with Undo shows again at once, first in line until a state asked after Cockpit saved the Undo
  // arrives; while the save is on its way, `wantedAt` is Infinity.
  let wanted = null;
  let wantedAt = 0;
  // A deck or tag woken from Waiting asks for its next card the same way, naming none, until such a state arrives: a
  // board read sent before the wake saved still lists the deck or tag snoozed, and would drop the ask.
  let waking = false;
  // The Inbox row the user picked a card from, { id, row }: that row stands for the card on screen until it goes.
  let picked = null;
  // Inbox's card rows by their place in line (`lineKeys`): the board's card ids, their row keys and the next new key.
  let line = { ids: [], keys: [], next: 0 };
  // The step the user holds and how many card rows stood above it when they took it (`inboxCards`).
  let above = { step: null, rows: 0 };
  // Undo saves on their way, by card id, each a promise of whether Cockpit took it. A rating, snooze or drop of the card
  // waits for it, so Cockpit gets the change after the Undo that brought the card back.
  const bringing = new Map();
  // Fewer, More or Pause before Cockpit's state shows them.
  let chosen = null;
  // More new cards taken here for review day `day`, { day, today, savedAt }, before Cockpit's state shows them.
  let newToday = null;
  // A Take more on its way. A rating waits for it: Cockpit adds the more to the new cards already rated, so a card rated
  // first would count twice.
  let taking = Promise.resolve();
  // Confirmations sent to seed, as "id confirmed": a changed confirmation is sent again.
  const seeding = new Set();
  // FSRS-7, once fsrs.js has it ready; cards wait for it. It is taken at once: the page can draw its saved copy (SPEC
  // UI-91) before it finished loading, and a card that came only then replaced the step drawn first. The page's own
  // scripts (ui, toast) run after this one, so what needs them waits for the load. When fsrs.js did not load (errors.js
  // reports it), the rest of this file still runs: no card is drawn without the scheduler, and a card picked before a
  // reload or Back stays the pick the page's history names (FLASH-17).
  let scheduler = null;
  const loaded = new Promise((done) => document.addEventListener("DOMContentLoaded", done));
  const fsrs = window.CockpitFsrs ? CockpitFsrs.scheduler : Promise.reject(new Error("its script did not load"));
  fsrs.then((ready) => {
    scheduler = ready;
    loaded.then(() => { if (ui.state) safeRender(); });
  }, (error) => loaded.then(() => toast(`Couldn't load the flashcard scheduler: ${error.message}`, true)));

  const serverNow = () => new Date(Date.now() + ui.clockOffset);
  const revive = (state) => ({ ...state, dueAt: new Date(state.dueAt), lastReviewAt: state.lastReviewAt && new Date(state.lastReviewAt) });
  const plain = (state) => JSON.parse(JSON.stringify(state));

  function deckName(deck) {
    const words = deck.split("-").map((word) => (word.length <= 2 ? word.toUpperCase() : word));
    const name = words.join(" ");
    return name[0].toUpperCase() + name.slice(1);
  }

  function interval(from, to) {
    const minutes = Math.max(1, Math.round((to - from) / 60000));
    if (minutes < 60) return `${minutes} min`;
    const hours = Math.round(minutes / 60);
    if (hours < 24) return `${hours} h`;
    const days = Math.round(hours / 24);
    if (days < 60) return days === 1 ? "1 day" : `${days} days`;
    if (days < 365) return `${Math.round(days / 30)} mo`;
    return `${(days / 365).toFixed(1).replace(/\.0$/, "")} yr`;
  }

  function shortTerm(card, now) {
    const state = card.state;
    return Boolean(state && (state.state === 1 || state.state === 3) && state.lastReviewAt
      && now - Date.parse(state.lastReviewAt) < SHORT_TERM_MS);
  }

  // The board's cards, with the cards mid-session that came due since Cockpit sent it among those it lists mid-session,
  // in Cockpit's order: the card brought back first, then the cards mid-session by due time, then the rest as Cockpit
  // mixed them. A board saved on the device before Cockpit sent the cards mid-session lists none.
  function dueCards(board, now) {
    const came = (board.coming || []).filter((card) => Date.parse(card.state.dueAt) <= now && shortTerm(card, now));
    if (!came.length) return board.cards;
    const first = board.cards.filter((card) => card.id === board.woken);
    const others = board.cards.filter((card) => card.id !== board.woken);
    const mid = others.filter((card) => shortTerm(card, now));
    const rest = others.filter((card) => !shortTerm(card, now));
    const before = (a, b) => Date.parse(a.state.dueAt) - Date.parse(b.state.dueAt) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
    return [...first, ...[...mid, ...came].sort(before), ...rest];
  }

  function settings(board) {
    return chosen || { shift: board.shift, paused_until: board.paused_until, back_to_back: board.back_to_back };
  }

  // The due count sets the base notch; Fewer and More move the chosen one a notch from where it shows.
  function notchOf(board) {
    return Math.min(Math.max(NOTCHES.indexOf(board.base) + settings(board).shift, 0), NOTCHES.length - 1);
  }

  function pausedUntil(board, now) {
    const until = settings(board).paused_until;
    return until && Date.parse(until) > now ? new Date(until) : null;
  }

  // Seed: a card confirmed before its first review in Cockpit gets that confirmation as its first review, rated Good.
  async function seed(entry) {
    seeding.add(`${entry.id} ${entry.confirmed}`);
    const at = new Date(entry.confirmed);
    try {
      const s = scheduler;
      const state = plain(s.review({ card: s.newCard({ now: at }), grade: CockpitFsrs.Rating.Good, now: at }).card);
      await api("POST", "/api/flashcards/seed", { card_id: entry.id, state_after: state, reviewed_at: entry.confirmed });
    } catch (error) {
      toast(`Couldn't record flashcard ${entry.id}'s confirmation: ${error.message}`, true);
    }
  }

  // The card on screen while Cockpit still lists it unchanged. A pause chosen on another page puts it away here too,
  // unless it is mid-session.
  function stillShown(board, now) {
    if (!shown) return null;
    const listed = dueCards(board, now).find((one) => one.id === shown.card.id && open(one));
    // The card Undo brought back stays as it was while a board read before the Undo still leaves it out, or still lists
    // it with the schedule of the rating Undo takes back.
    const card = cardComing() && shown.card.id === wanted && !settled.has(wanted) ? shown.card : listed;
    const away = pausedUntil(board, now) && !shortTerm(shown.card, now);
    return card && !away && JSON.stringify(card.state) === JSON.stringify(shown.card.state) ? card : null;
  }

  // How many finished steps bring a card up after a rating; 0 back to back.
  function paceOf(board) {
    return settings(board).back_to_back ? 0 : NOTCHES[notchOf(board)];
  }

  // How many steps the server's state still has in the user's queue are done, dismissed, snoozed or handed off on this
  // page: the server counts each toward the pace once it saves the press.
  function stepsFinishing(state) {
    const kept = new Set([...state.queue, ...state.ready_next].map((step) => step.id));
    return ui.state.queue.filter((step) => !kept.has(step.id)).length;
  }

  // The card that comes up before `first`, the queue's first step in `state`, by the pace and the pause; or null.
  function upNext(first, state, now) {
    const board = state.flashcards;
    const paused = Boolean(pausedUntil(board, now));
    const back = wanted && dueCards(board, now).find((card) => card.id === wanted && open(card));
    // While all cards are snoozed, the card Undo brought back waits with them unless it is mid-session, as
    // `stillShown` would put it away; another card mid-session can still come up.
    const held = back && paused && !shortTerm(back, now);
    // Until a board read after the Undo arrives, no other card takes the place of the one Undo brought back, unless it
    // was rated, snoozed or dropped here since.
    if (!held && (back || (cardComing() && !settled.has(wanted)))) return back || null;
    const cards = dueCards(board, now).filter((card) => open(card) && (!paused || shortTerm(card, now)));
    return cards.length && comesNow(first, state) ? cards[0] : null;
  }

  // Whether the first due card comes up now in place of `first`, the queue's first step in `state`, by the pace. A card
  // mid-session waits for the pace too, so Fewer holds right after cards back to back (FLASH-3); `upNext` keeps only
  // cards mid-session while all cards are snoozed.
  function comesNow(first, state) {
    const board = state.flashcards;
    // The board's `ready` counted the steps since the last rating; after one made here, the count starts again, so
    // until Cockpit has it no card comes between steps. A step finishing here may predate that rating, so it counts
    // only without one. The step finishing here that reaches the pace brings the card at once: shown until Cockpit
    // counts it, the next step would start its timer (UI-19) and keep the card behind it.
    const local = settled.size || heldDecks.size || heldTags.size;
    const finishing = stepsFinishing(state);
    const reached = !local && (board.steps === null || (board.steps ?? 0) + finishing >= paceOf(board));
    // Back to back, the next card follows a rating at once, before any step.
    return reached || !first || settings(board).back_to_back;
  }

  // The card Next up shows in place of `first`, the queue's first step, or null.
  function nextCard(first, state) {
    const board = state.flashcards;
    if (!board || !scheduler) return null;
    for (const entry of board.seed) if (!seeding.has(`${entry.id} ${entry.confirmed}`)) seed(entry);
    forgetSaved();
    const now = serverNow();
    const kept = stillShown(board, now);
    if (kept) {
      if (!cardComing()) wanted = null;
      shown.card = kept;
      shown.behind = first ? first.id : null;
      if (look(board) !== shown.look) draw(board);
      return shown.el;
    }
    // The card left Next up without a rating here: a pause, the card leaving its mid-session hour while all cards are
    // snoozed or leaving the board's first due cards, or a change on another page.
    if (shown) keep(shown);
    shown = null;
    if (picked && picked.id !== wanted) picked = null;
    const card = upNext(first, state, now);
    // The card Undo or Waiting brought back takes its place in line once, from the first state that lists it.
    if (!cardComing()) wanted = null;
    if (!card) return null;
    const draft = drafts.get(card.id);
    const fits = draft && draft.schedule === JSON.stringify(card.state);
    // A draft for another schedule stays: the card may show here from a board that has not caught up with an Undo yet.
    if (fits) drafts.delete(card.id);
    const asking = (fits && draft.asking) || null;
    const answer = (fits && draft.answer) || answerBox(card.id);
    shown = { card, shownIn: first && !settings(board).back_to_back ? "between_steps" : "back_to_back", shownAt: Date.now(), revealedAt: null,
      asking, answer, behind: first ? first.id : null, leftAt: null, byItself: picked?.id !== card.id };
    shown.el = h("div", { class: "fc fcA", "data-card": card.id });
    draw(board);
    return shown.el;
  }

  // Changes made here that a state asked for after Cockpit saved them already shows.
  function forgetSaved() {
    for (const [id, savedAt] of settled) if (savedAt !== null && ui.stateAskedAt > savedAt) settled.delete(id);
    for (const [deck, savedAt] of heldDecks) if (savedAt !== null && ui.stateAskedAt > savedAt) heldDecks.delete(deck);
    for (const [tag, savedAt] of heldTags) if (savedAt !== null && ui.stateAskedAt > savedAt) heldTags.delete(tag);
    for (const [id, entry] of snoozes) if (entry.savedAt !== null && ui.stateAskedAt > entry.savedAt) snoozes.delete(id);
    for (const [deck, entry] of deckSnoozes) if (entry.savedAt !== null && ui.stateAskedAt > entry.savedAt) deckSnoozes.delete(deck);
    for (const [tag, entry] of tagSnoozes) if (entry.savedAt !== null && ui.stateAskedAt > entry.savedAt) tagSnoozes.delete(tag);
    for (const [id, entry] of holds) if (entry.savedAt !== null && ui.stateAskedAt > entry.savedAt) holds.delete(id);
    if (chosen && chosen.savedAt && ui.stateAskedAt > chosen.savedAt) chosen = null;
    if (newToday && newToday.savedAt && ui.stateAskedAt > newToday.savedAt) newToday = null;
  }

  // The card rows Inbox lists among its steps (sidebar.js `flashcardRows`, SPEC FLASH-17), up to three. They are
  // placeholders, each named Flashcard: how many cards are due sets the rows and their places, and the card a row shows
  // is decided when it comes up. `after` is how many of the queue's steps come before a row: the card Next up shows or
  // would show in place of `first`, the queue's first step, comes first, and each other waits for the pace's steps
  // after the one before. `next` marks the row standing for the card Next up shows or
  // would show; a click on any row shows the best card now (`pick`) without moving a row, and that row stands for it.
  // `due` is how many cards are due, for Inbox's heading, or null while all cards are snoozed.
  function inboxCards(state, first) {
    const board = state.flashcards;
    if (!board || !scheduler) return { due: null, cards: [] };
    forgetSaved();
    const now = serverNow();
    const paused = Boolean(pausedUntil(board, now));
    const pace = paceOf(board);
    const kept = stillShown(board, now);
    const head = kept || upNext(first, state, now);
    const lined = (paused || cardComing() ? [] : dueCards(board, now).filter(open)).slice(0, 3);
    // A card not among the board's next three, such as one Undo brought back before the board lists it, leads.
    const brought = Boolean(head) && !lined.some((card) => card.id === head.id);
    if (brought) lined.splice(0, lined.length, head, ...lined.slice(0, 2));
    // The card Next up shows leads unless the user picked a lower row for it: a card rated Again that comes due while
    // another card shows goes ahead of it in the board's order, and would push the card on screen to the second row.
    const lower = Boolean(head) && picked?.id === head.id && picked.row > 0;
    const behind = head && !lower ? lined.findIndex((card) => card.id === head.id) : -1;
    if (behind > 0) lined.unshift(...lined.splice(behind, 1));
    // The board counts the steps finished since the last rating, and the steps finishing here count as comesNow counts
    // them, so a Send moves no row; after a rating made here, the count starts again.
    const local = settled.size || heldDecks.size || heldTags.size;
    const finished = local ? 0 : (board.steps ?? 0) + stepsFinishing(state);
    const afters = [];
    for (const card of lined) {
      const last = afters.at(-1);
      // A card that came up by itself stays first even when Fewer has since raised the pace past the steps done, also
      // once its row is clicked; a card a row brought up keeps that row's place (FLASH-17).
      afters.push(last === undefined ? (brought || (kept && shown.byItself) || comesNow(first, state) ? 0
        : Math.max(pace - finished, 0))
        : last + pace);
    }
    // The step the user is on keeps the place it showed at (NEXT-16): the card rows above it when the user took it stay
    // above, and a card that comes due meanwhile gets its row below it, where Next up shows the card once that step is
    // done (sidebar.js `renderSelected`). A picked card row shows its card without moving a row (FLASH-17); once that
    // card is rated, snoozed or dropped, the rows take the board's order again.
    const holding = stepHoldsNext(first) ? first.id : null;
    if (!ui.cardAsked && holding !== above.step) above = { step: holding, rows: afters.filter((after) => after === 0).length };
    if (holding !== null && holding === above.step && (!ui.cardAsked || lined.some((card) => card.id === ui.cardAsked))
      && afters[above.rows] === 0) {
      for (let at = above.rows; at < afters.length; at++) afters[at] += 1;
    }
    const ids = lined.map((card) => card.id);
    if (head && picked?.id === head.id) {
      ids.splice(ids.indexOf(head.id), 1);
      ids.splice(Math.min(picked.row, ids.length), 0, head.id);
    }
    // Keyed after the picked row takes its card, so the row that goes when that card is rated is the picked one.
    const keys = lineKeys(ids);
    const pick = (head || lined[0])?.id;
    return {
      due: paused ? null : board.due,
      cards: ids.map((id, index) => ({
        id, key: keys[index], row: index, pick, title: "Flashcard", mark: svg(MARK), after: afters[index],
        next: id === head?.id, later: index > 0 && id !== head?.id,
      })),
    };
  }

  // Keys for Inbox's card rows, given the card ids in the rows' order. The rows keep their keys in order and the cards
  // fill them in line: a card that leaves the line leaves its key to a card that comes, so a newly due card or a
  // reordered board moves no row (motion.js `data-glide`). A card rated, snoozed or dropped here takes its key along
  // and the rows behind it move up; a further card takes a new key at the end.
  function lineKeys(ids) {
    let coming = ids.filter((id) => !line.ids.includes(id)).length;
    const keys = line.ids.flatMap((id, index) => {
      if (ids.includes(id)) return [line.keys[index]];
      if (!coming || settled.has(id)) return [];
      coming -= 1;
      return [line.keys[index]];
    });
    let next = line.next;
    while (keys.length < ids.length) keys.push(next++);
    line = { ids, keys, next };
    return keys;
  }

  // Shows card `id` in Next up now; the card it replaces stays due and keeps its typed answer and change request. `row`
  // is the Inbox row picked for it, which then stands for it, or null to keep the row it had (Back and Forward).
  // Returns whether the board still lists the card, which a card Back or Forward returns to may no longer be.
  function pickCard(id, row) {
    const board = ui.state.flashcards;
    if (!board || !dueCards(board, serverNow()).some((card) => card.id === id && open(card))) return false;
    picked = row === null ? (picked?.id === id ? picked : null) : { id, row };
    if (shown?.card.id === id) return true;
    if (shown) keep(shown);
    shown = null;
    wanted = id;
    wantedAt = 0;
    waking = false;
    return true;
  }

  // The Inbox row card `id` was picked from, while it stands for that card; null otherwise.
  function pickedRow(id) {
    return picked?.id === id ? picked.row : null;
  }

  // Back or Forward to a place where no card was picked, or opening a task, puts the picked card back among the due
  // cards, with its typed answer and change request kept.
  function putBack() {
    if (shown) keep(shown);
    shown = null;
    wanted = null;
    waking = false;
    picked = null;
  }

  // Whether the card Undo brought back, or the next card of a deck or tag woken from Waiting, may still be missing from
  // the board: no state asked after the Undo or the wake has arrived.
  function cardComing() {
    return (wanted !== null || waking) && ui.stateAskedAt <= wantedAt;
  }

  function cardHtml(className, html) {
    const el = h("div", { class: className });
    el.innerHTML = html;
    return el;
  }

  function svg(markup) {
    const holder = document.createElement("div");
    holder.innerHTML = markup;
    return holder.firstElementChild;
  }

  function keyHint(key) {
    return h("kbd", { text: key });
  }

  // What the drawn card depends on: its text and the pace, count and pause it shows.
  function look(board) {
    const { shift, paused_until, back_to_back } = settings(board);
    return JSON.stringify([shown.card, board.due, board.base, board.day_ends, [shift, paused_until, back_to_back],
      unreadNote(board, shown.card)?.textContent, asksMore(shown.card)]);
  }

  // Whether `card`, the first new card past today's, asks how many more new cards to take today (SPEC FLASH-26). Once
  // more are taken here, it shows as the first of them.
  function asksMore(card) {
    return Boolean(card.ask_more) && !(newToday && newToday.day === card.ask_more.day && newToday.today > card.ask_more.today);
  }

  function draw(board) {
    const { card, el } = shown;
    shown.look = look(board);
    // The keys follow the face drawn, which can lag the board while an answer is typed.
    shown.asks = asksMore(card);
    if (shown.asks) {
      el.replaceChildren(h("div", { class: "fc-meta" }, svg(MARK), h("span", { class: "deck", text: "New cards" })),
        askFace(card.ask_more));
      return;
    }
    const revealed = shown.revealedAt !== null;
    const meta = h("div", { class: "fc-meta" }, svg(MARK),
      h("span", { class: "deck", text: deckName(card.deck) }), h("span", { text: "· Flashcard" }), h("span", { class: "grow" }),
      h("span", { text: `${board.due} due` }), cardMenu(board));
    const box = shown.answer;
    const yours = box.value.trim();
    const sheet = h("div", { class: "sheet" },
      card.new && newTag(),
      unreadNote(board, card),
      cardHtml("fc-front", card.front),
      !revealed && h("div", { class: "fc-answer" }, box, keyHint("W")),
      revealed && [yours && h("div", { class: "fc-yours" }, h("span", { text: "You wrote" }), h("p", { text: yours })),
        h("div", { class: "fold" }), cardHtml("fc-back", card.back), card.explanation && cardHtml("fc-why", card.explanation)]);
    const typing = shown.asking && document.activeElement === shown.asking;
    el.replaceChildren(meta, sheet, ...(revealed ? [actions(), rateRow()] : [showButton()]), settingsRow(board));
    if (typing) shown.asking.focus();
    // Next up puts a new card on the page after this draw, so the box measures its text a frame later.
    if (!revealed) requestAnimationFrame(() => box.isConnected && fit(box));
  }

  // Today's new cards are done: take a few more, or stop for today.
  function askFace(ask) {
    const sizes = [5, 10].filter((n) => n < ask.waiting);
    if (ask.waiting <= 20) sizes.push(ask.waiting);
    return h("div", { class: "sheet fc-more" },
      h("p", { class: "fc-more-done", text: `Today's ${ask.today} new ${ask.today === 1 ? "card is" : "cards are"} done` }),
      h("p", { class: "fc-more-wait", text: `${ask.waiting} more ${ask.waiting === 1 ? "waits" : "wait"}. Take more today?` }),
      h("div", { class: "fc-more-pick" },
        sizes.map((n) => h("button", { type: "button", onclick: () => takeMore(ask, n) },
          n === ask.waiting && n > 1 ? `All ${n}` : `${n} more`)),
        h("button", { class: "quiet", type: "button", onclick: enoughToday }, "Enough for today", keyHint("X"))));
  }

  // Raises today's new cards by `n`; the asking card shows at once as the first of them.
  async function takeMore(ask, n) {
    const before = newToday;
    const mine = { day: ask.day, today: ask.today + n, savedAt: null };
    newToday = mine;
    if (shown) shown.shownAt = Date.now();
    redrawCard();
    const request = api("POST", "/api/flashcards/new-today", { day: mine.day, more: n, enough: false });
    taking = request.then(() => {}, () => {});
    try {
      await request;
      mine.savedAt = Date.now();
      refresh();
    } catch (error) {
      if (newToday === mine) newToday = before;
      toast(`Couldn't take more new cards: ${error.message}`, true);
      safeRender();
    }
  }

  // No more new cards today: the asking card goes until tomorrow, with Undo.
  async function enoughToday() {
    const was = shown;
    if (!was) return;
    const { card } = was;
    const ask = card.ask_more;
    settled.set(card.id, null);
    was.leftAt = Date.now();
    shown = null;
    redrawCard();
    if (!await afterUndo(card.id)) return;
    try {
      await api("POST", "/api/flashcards/new-today", { day: ask.day, more: 0, enough: true });
      settled.set(card.id, Date.now());
      toast("No more new cards today", false, { label: "Undo", run: () => bringBack(card.id, was.behind, was,
        "/api/flashcards/new-today", { day: ask.day, more: 0, enough: false }) });
    } catch (error) {
      settled.delete(card.id);
      if (!shown) shown = was;
      toast(`Couldn't stop new cards for today: ${error.message}`, true);
      safeRender();
    }
  }

  // A card's first showing is marked on its top line. Rating it keeps the card as it is (SPEC FLASH-6).
  function newTag() {
    return h("span", { class: "fc-newtag" }, "New card");
  }

  // Why the words the card was snoozed in could not be read, on the card until it is rated or snoozed again, as on a
  // step (app.js `snoozeUnreadNote`); or null.
  function unreadNote(board, card) {
    const entry = (board.snooze_reads || {})[card.id];
    const rated = card.state?.lastReviewAt;
    if (!entry || entry.status !== "unread" || (rated && new Date(rated) > new Date(entry.at))) return null;
    return h("p", { class: "snooze-unread", title: `You typed “${entry.words}”` }, icon("clock"), `Not snoozed: ${entry.reason}`);
  }

  // The answer typed before the answer shows (SPEC FLASH-18): optional, one line that grows with its text.
  // Its data-key lets a redraw of Next up give the box its focus back (Safari keeps the focus there when a card button is pressed).
  function answerBox(id) {
    const box = h("textarea", { rows: 1, maxlength: 4000, "aria-label": "Your answer", "aria-keyshortcuts": "W", "data-key": `flashcard:answer:${id}`,
      placeholder: "Type your answer, or just show it", oninput: () => fit(box), onfocus: () => { fit(box); hintShowKey(); }, onblur: hintShowKey,
      onkeydown: (event) => {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          event.stopPropagation();
          reveal();
        } else if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          box.blur();
        }
      } });
    return box;
  }

  // Behind Settings or a session, Next up is hidden and the box measures 0, so its one row sets its height until it shows.
  function fit(box) {
    box.style.height = "auto";
    if (box.scrollHeight) box.style.height = `${box.scrollHeight}px`;
  }

  function focusAnswer() {
    const box = shown.answer;
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  }

  function redraw() {
    if (shown) draw(ui.state.flashcards);
  }

  // With the cursor in the answer box, Space types a space and Enter shows the answer.
  function showKey() {
    return document.activeElement === shown.answer ? "Enter" : "Space";
  }

  function showButton() {
    return h("button", { class: "fc-show", type: "button", onclick: reveal }, "Show answer", keyHint(showKey()));
  }

  function hintShowKey() {
    const hint = shown?.el.querySelector(".fc-show kbd");
    if (hint) hint.textContent = showKey();
  }

  function actions() {
    if (shown.asking) {
      const box = shown.asking;
      return h("div", { class: "fc-ask" }, box,
        h("div", { class: "hint" }, h("span", { text: "Send to rate it once changed" }),
          h("span", { class: "grow" }), h("button", { type: "button", onclick: closeAsk }, "Cancel"),
          h("button", { type: "button", class: "send", title: "Rate it once it's changed (Ctrl+Enter)",
            onclick: sendAsk }, icon("send"), "Send")));
    }
    return h("div", { class: "fc-acts" },
      shown.card.new && h("button", { type: "button", onclick: dropCard }, svg(BIN), h("span", { text: "Drop" }), keyHint("X")),
      h("span", { class: "grow" }),
      h("button", { type: "button", onclick: openAsk }, icon("pencil"), h("span", { text: "Ask for a change" }), keyHint("R")));
  }

  function rateRow() {
    const row = h("div", { class: "fc-rate", role: "group", "aria-label": "How well did you know it?" },
      RATINGS.map(([grade, name]) => h("button", { class: grade === 3 ? "good" : null, type: "button", "data-grade": grade,
        title: grade === 3 ? "E also rates Good, as it closes a step" : null, onclick: () => rate(grade) }, h("span", {}, name, keyHint(String(grade))), h("small", { text: " " }))));
    labelIntervals(row);
    return row;
  }

  function labelIntervals(row) {
    const s = scheduler;
    const now = serverNow();
    const base = shown.card.state ? revive(shown.card.state) : s.newCard({ now });
    for (const { grade, card } of s.preview({ card: base, now })) {
      const label = row.querySelector(`[data-grade="${grade}"] small`);
      if (label) label.textContent = interval(now, card.dueAt);
    }
  }

  function settingsRow(board) {
    const now = serverNow();
    const until = pausedUntil(board, now);
    if (until) {
      // Only a card mid-session shows while all are snoozed; it can still be snoozed on its own.
      return h("div", { class: "fc-settings" }, h("span", { text: `All cards snoozed until ${when(until)}` }),
        h("button", { type: "button", onclick: () => choose({ ...settings(board), paused_until: null }) }, "Resume"));
    }
    const { shift, back_to_back } = settings(board);
    const notch = notchOf(board);
    const pace = back_to_back ? 0 : NOTCHES[notch];
    const moveTo = (to) => choose({ shift: to - NOTCHES.indexOf(board.base), back_to_back: false, paused_until: null });
    // Fewer from back to back gives one card after every step, whatever the shift said before.
    const fewer = () => moveTo(back_to_back ? NOTCHES.length - 1 : notch - 1);
    const more = () => notch === NOTCHES.length - 1 ? choose({ shift, back_to_back: true, paused_until: null }) : moveTo(notch + 1);
    const words = pace === 0 ? "Cards back to back" : pace === 1 ? "One card after every step" : `One card every ${pace} steps`;
    return h("div", { class: "fc-settings" }, h("span", { text: words }),
      h("button", { type: "button", disabled: !back_to_back && notch <= 0, onclick: fewer }, "Fewer"),
      h("button", { type: "button", disabled: back_to_back, onclick: more }, "More"));
  }

  const later = (ms) => () => new Date(serverNow().getTime() + ms);

  const MENU_KEY = "menu:flashcard";

  // The card's tags a menu offers to snooze: each of its own and every one above it ("history" and "history::rome"
  // for "history::rome::empire"), parents first. The needs:: tags say what a card needs to show, not its subject.
  function snoozableTags(card) {
    const tags = new Set();
    for (const tag of card.tags || []) {
      if (tag === "needs" || tag.startsWith("needs::")) continue;
      const parts = tag.split("::");
      tags.add(tag);
      for (let depth = 1; depth < parts.length; depth += 1) tags.add(parts.slice(0, depth).join("::"));
    }
    return [...tags].sort();
  }

  const tagName = (tag) => tag.split("::").join(" › ");

  // The card's front as one line of plain text, cut to `length`.
  function frontWords(card, length) {
    const words = cardHtml("", card.front).textContent.trim().replace(/\s+/g, " ");
    return words.length > length ? `${words.slice(0, length - 1)}…` : words;
  }

  // The card's ⋯, as a step's (app.js `stepMenu`, VIEW-29): Snooze this card, to a time or in the user's words, its
  // deck, one of its tags or all cards, No mic, and Drop. While all cards are snoozed, the settings row below the card has
  // Resume, so the menu holds no Snooze all cards.
  function cardMenu(board) {
    const { card } = shown;
    const snoozeKey = `${MENU_KEY}:snooze`;
    const deckKey = `${MENU_KEY}:deck`;
    const tagKey = `${MENU_KEY}:tag`;
    const allKey = `${MENU_KEY}:all`;
    const micKey = `${MENU_KEY}:mic`;
    const el = h("details", { class: "menu step-menu fc-menu" });
    el.open = ui.open.has(MENU_KEY);
    const forget = () => { for (const key of [MENU_KEY, snoozeKey, deckKey, tagKey, allKey, micKey]) ui.open.delete(key); };
    rememberOpen(el, (open) => { if (open) ui.open.add(MENU_KEY); else forget(); });
    const close = () => {
      forget();
      el.open = false;
    };
    // Each choice snoozes until the time it shows, worked out again whenever the menu opens.
    const items = [];
    const stamp = () => {
      for (const item of items) {
        item.at = item.until();
        item.button.title = `Until ${when(item.at)}`;
        item.time.data = when(item.at);
      }
    };
    el.addEventListener("toggle", () => {
      if (el.open) return stamp();
      for (const choices of el.querySelectorAll(".menu-choices")) choices.hidden = true;
      for (const opener of el.querySelectorAll(".menu-opens")) opener.setAttribute("aria-expanded", "false");
    });
    // Up and Down move through the entries the menu shows, Home and End go to its ends, as in a step's menu.
    el.addEventListener("keydown", (event) => {
      if (!el.open || !["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
      const entries = [...el.querySelectorAll(".menu-list [role^=menuitem]")].filter((entry) => entry.getClientRects().length);
      if (!entries.length) return;
      event.preventDefault();
      event.stopPropagation();
      const at = entries.indexOf(document.activeElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? entries.length - 1
        : event.key === "ArrowDown" ? (at + 1) % entries.length : (at <= 0 ? entries.length : at) - 1;
      entries[next].focus();
    });
    // `choices` are [label, until, key hint]; `run` takes the time and the choice's label. `other`, or null, ends the
    // list.
    const opens = (key, mark, words, choices, run, other) => {
      const open = ui.open.has(key);
      const list = h("div", { class: "menu-choices", role: "group", "aria-label": words, hidden: !open },
        choices.map(([label, until, hint]) => {
          const item = { until, at: null, time: document.createTextNode("") };
          item.button = h("button", { type: "button", role: "menuitem", onclick: () => { close(); run(item.at, label); } },
            h("span", { class: "menu-label", text: label }),
            h("span", { class: "when" }, hint && h("kbd", { class: "menu-key", text: hint }), item.time));
          items.push(item);
          return item.button;
        }), other);
      const opener = h("button", { type: "button", class: "menu-opens", role: "menuitem", "aria-expanded": String(open),
        onclick: () => {
          const show = list.hidden;
          list.hidden = !show;
          opener.setAttribute("aria-expanded", String(show));
          if (show) ui.open.add(key); else ui.open.delete(key);
        } }, h("span", { class: "menu-label" }, mark, words), h("span", { class: "when" }, icon("chevron-right")));
      return [opener, list];
    };
    const reviewDays = (label, index) => {
      const end = board.day_ends?.[index];
      return end ? [[label, () => new Date(end)]] : [];
    };
    const today = reviewDays("Rest of today", 0);
    const deckTimes = [...today, ...reviewDays("3 days", 2), ...reviewDays("1 week", 6)];
    const times = [["5 minutes", later(5 * 60000)], ["2 hours", later(SNOOZE_KEY_MS), "Z"], ["12 hours", later(12 * 3600000)],
      ["3 days", later(3 * 86400000)], ...today].sort((a, b) => a[1]() - b[1]());
    const { shift, back_to_back } = settings(board);
    const snoozeAll = async (until) => {
      if (await choose({ shift, back_to_back, paused_until: until.toISOString() })) {
        toast(`All cards snoozed until ${when(until)}`, false,
          { label: "Undo", run: () => choose({ shift, back_to_back, paused_until: null }) });
      }
    };
    // A new card has Drop beside Ask for a change once its answer shows, until a change request takes that row.
    const drop = !(card.new && shown.revealedAt !== null && !shown.asking) && h("button", { type: "button", role: "menuitem", onclick: () => { close(); dropCard(); } },
      h("span", { class: "menu-label" }, svg(BIN), "Drop card"), h("span", { class: "when" }, h("kbd", { class: "menu-key", text: "X" })));
    const otherTime = h("button", { type: "button", role: "menuitem", onclick: () => { close(); snoozeInWords(card, ""); } },
      h("span", { class: "menu-label", text: "Other time…" }));
    // A tag snoozes for three review days, the middle of a deck's choices, so its list names only the tags.
    const tags = snoozableTags(card);
    const noMicMenu = opens(micKey, icon("mic-off"), "No mic",
      noMicTimes().map(([label], index) => [label, () => noMicTimes()[index][1]]), noMic, null);
    noMicMenu[0].title = NO_MIC_TIP;
    const groups = [
      [...opens(snoozeKey, icon("clock"), "Snooze", times, (until) => snoozeCard(card, until, null), otherTime),
        ...noMicMenu,
        ...(deckTimes.length ? opens(deckKey, svg(MARK), `Snooze ${deckName(card.deck)} cards`, deckTimes, snoozeDeck, null) : []),
        ...(tags.length && board.day_ends?.[2] ? opens(tagKey, svg(TAG), "Snooze a tag for 3 days",
          tags.map((tag) => [tagName(tag), () => new Date(board.day_ends[2])]),
          (until, label) => snoozeTag(tags.find((tag) => tagName(tag) === label), until), null) : []),
        ...(pausedUntil(board, serverNow()) ? [] : opens(allKey, icon("stack"), "Snooze all cards",
          [["30 minutes", later(30 * 60000)], ["2 hours", later(2 * 3600000)], ...today], snoozeAll, null))],
      [drop],
    ].map((members) => members.filter(Boolean)).filter((members) => members.length);
    const name = "Snooze or drop this card";
    el.append(h("summary", { class: "button icon-only step-menu-key", title: name, "aria-label": name }, icon("more")),
      h("div", { class: "menu-list", role: "menu", "aria-label": name },
        groups.map((members) => h("div", { class: "menu-group", role: "none" }, members))));
    stamp();
    return el;
  }

  async function choose(next) {
    const before = chosen;
    const mine = { shift: next.shift, paused_until: next.paused_until, back_to_back: next.back_to_back, savedAt: null };
    chosen = mine;
    if (next.paused_until && shown && !shortTerm(shown.card, serverNow())) {
      keep(shown);
      shown = null;
      Motion.fromTop();
    }
    redrawCard();
    try {
      await api("PUT", "/api/flashcards/settings", { shift: next.shift, paused_until: next.paused_until,
        back_to_back: next.back_to_back });
      mine.savedAt = Date.now();
      return true;
    } catch (error) {
      if (chosen === mine) chosen = before;
      toast(`Couldn't change the flashcard pace: ${error.message}`, true);
      safeRender();
      return false;
    }
  }

  function reveal() {
    if (!shown || shown.revealedAt !== null) return;
    shown.revealedAt = Date.now();
    redraw();
    shown.el.querySelector(".fc-rate .good")?.focus({ preventScroll: true });
  }

  function openAsk() {
    if (!shown || shown.revealedAt === null) return;
    if (!shown.asking) {
      shown.asking = h("textarea", { rows: 3, maxlength: 4000, "aria-label": "What should change on this card?", "data-key": `flashcard:ask:${shown.card.id}`,
        placeholder: "What should change on this card?",
        onkeydown: (event) => {
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeAsk(); }
          else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); event.stopPropagation(); sendAsk(); }
        } });
    }
    redraw();
    shown.asking.focus();
  }

  function closeAsk() {
    if (!shown) return;
    shown.asking = null;
    redraw();
  }

  // Sends the change request on its own, without a rating: the card leaves Next up and waits in Waiting until an edit
  // changes it, then comes back right after the cards mid-session, to rate then.
  async function sendAsk() {
    const was = shown;
    const box = was?.asking;
    const comment = box ? box.value.trim() : "";
    if (!comment) { box?.focus(); return; }
    const { card } = was;
    settled.set(card.id, null);
    const mine = { id: card.id, deck: card.deck, front: card.front, asked_at: serverNow().toISOString(),
      savedAt: null };
    holds.set(card.id, mine);
    was.leftAt = Date.now();
    shown = null;
    Motion.fromTop();
    redrawCard();
    // The whole send, Undo's wait included, so a press on its Waiting row meanwhile waits for it (endHold).
    const undoFailed = new Error("Undo failed");
    mine.saving = afterUndo(card.id).then((undone) => {
      if (!undone) throw undoFailed;
      return api("POST", "/api/flashcards/change", { card_id: card.id, card_version: card.version, comment });
    });
    try {
      await mine.saving;
      settled.set(card.id, Date.now());
      mine.savedAt = Date.now();
      toast("Sent: it returns once changed", false,
        { label: "Bring back", run: () => endHold(card.id, mine.asked_at) });
    } catch (error) {
      if (error === undoFailed) {
        if (holds.get(card.id) === mine) holds.delete(card.id);
        return safeRender();
      }
      settled.delete(card.id);
      if (holds.get(card.id) === mine) holds.delete(card.id);
      if (!shown) shown = was;
      else keep(was);
      toast(`Couldn't send your change: ${error.message}`, true);
      safeRender();
    }
  }

  async function rate(grade) {
    const was = shown;
    if (!was || was.revealedAt === null) return;
    const now = serverNow();
    const s = scheduler;
    const { card } = was;
    const base = card.state ? revive(card.state) : s.newCard({ now });
    const next = s.review({ card: base, grade, now }).card;
    const after = plain(next);
    const comment = was.asking ? was.asking.value.trim() : "";
    const answer = was.answer.value.trim();
    // A new card rated without a change request is kept as it is: the rating confirms it.
    const looksGood = card.new && !comment;
    settled.set(card.id, null);
    was.leftAt = Date.now();
    if (shown === was) shown = null;
    Motion.fromTop();
    redrawCard();
    if (!await afterUndo(card.id)) return;
    await taking;
    try {
      await api("POST", "/api/flashcards/review", {
        card_id: card.id, rating: grade, reveal_ms: was.revealedAt - was.shownAt, rate_ms: was.leftAt - was.revealedAt,
        state_before: card.state, state_after: after, shown_in: was.shownIn, card_version: card.version,
        looks_good: looksGood,
        comment: comment || null, answer: answer || null, reviewed_at: now.toISOString(),
      });
      settled.set(card.id, Date.now());
      const name = RATINGS.find(([value]) => value === grade)[1];
      // Undo takes back the rating and its confirmation; the card comes back as it was, with its answer showing. A change
      // request already went to the flashcards session.
      toast(comment ? `Rated ${name} and sent your change` : `Rated ${name}: back in ${interval(now, next.dueAt)}`, false,
        { label: "Undo", run: () => bringBack(card.id, was.behind, { ...was, asking: null }, "/api/flashcards/undo-review",
          { card_id: card.id, state_after: after, looks_good: looksGood }) });
    } catch (error) {
      settled.delete(card.id);
      if (!shown) shown = was;
      else keep(was);
      toast(`Couldn't save the rating: ${error.message}`, true);
      safeRender();
    }
  }

  // Waits for an Undo of the card on its way. When Cockpit refused it, the card is gone again and the change made to it
  // since is dropped; the refusal already showed.
  async function afterUndo(id) {
    const saving = bringing.get(id);
    if (!saving || await saving) return true;
    safeRender();
    return false;
  }

  // What was typed on a card that leaves Next up, for when it shows again in this tab with the same schedule.
  function keep(was) {
    const asking = was.asking?.value.trim() ? was.asking : null;
    const answer = was.answer.value.trim() ? was.answer : null;
    if (asking || answer) drafts.set(was.card.id, { schedule: JSON.stringify(was.card.state), asking, answer });
  }

  // Snooze `card` until `until`. With `words`, the user's words for the time ({ text, tz }), `until` is the stand-in
  // time it sleeps until while Cockpit reads them (app.js `openSnoozeWords`). The card need not be on screen: Other
  // time… on a toast snoozes the card it names.
  async function snoozeCard(card, until, words) {
    const was = shown && shown.card.id === card.id ? shown : null;
    settled.set(card.id, null);
    const mine = { id: card.id, until: until.toISOString(), deck: card.deck, front: card.front, reading: Boolean(words),
      savedAt: null };
    snoozes.set(card.id, mine);
    const read = words && { card, words: words.text, id: null, was };
    if (read) wordReads.set(card.id, read);
    else wordReads.delete(card.id);
    if (was) {
      was.leftAt = Date.now();
      shown = null;
      Motion.fromTop();
    }
    redrawCard();
    if (!await afterUndo(card.id)) {
      if (snoozes.get(card.id) === mine) snoozes.delete(card.id);
      if (read && wordReads.get(card.id) === read) wordReads.delete(card.id);
      return safeRender();
    }
    try {
      mine.saving = api("POST", "/api/flashcards/snooze", { card_id: card.id, until: mine.until, ends: null, ...(words && { words }) });
      const { read_id } = await mine.saving;
      if (read) read.id = read_id;
      settled.set(card.id, Date.now());
      mine.savedAt = Date.now();
      if (was) keep(was);
      toast(words ? `Snoozed while Cockpit reads “${words.text}”` : `Snoozed until ${when(until)}`, false,
        { label: "Undo",
          run: () => unsnooze(card.id, read ? readUntil(card.id, read, mine.until) : mine.until, () => read?.id ?? null, was) });
      // A read that ended before the snooze's answer came is told now.
      if (read) noticeReads(ui.state);
    } catch (error) {
      settled.delete(card.id);
      if (snoozes.get(card.id) === mine) snoozes.delete(card.id);
      if (read && wordReads.get(card.id) === read) wordReads.delete(card.id);
      if (was && !shown) shown = was;
      else if (was) keep(was);
      toast(`Couldn't snooze the card: ${error.message}`, true);
      safeRender();
    }
  }

  // Other time…: the user types when the card comes back, as for a step (app.js `openSnoozeWords`); `words` fills the
  // field.
  function snoozeInWords(card, words) {
    openSnoozeWords(frontWords(card, 120), null, words, (until, typed) => snoozeCard(card, new Date(until), typed));
  }

  // Tells how Cockpit read the words of a snooze this page sent, once the read is done: the time it moved the snooze
  // to, with Undo, or the reason the card is back, with Other time… to type them again.
  function noticeReads(state) {
    const reads = (state.flashcards && state.flashcards.snooze_reads) || {};
    for (const [id, sent] of wordReads) {
      const entry = reads[id];
      if (!sent.id || entry?.id !== sent.id || entry.status === "reading") continue;
      wordReads.delete(id);
      const tip = `You typed “${entry.words}”`;
      if (entry.status === "read") {
        toast(`Snoozed until ${when(new Date(entry.until))}`, false, { label: "Undo", run: () => unsnooze(id, entry.until, () => sent.id, sent.was) }, tip);
      } else {
        // Not snoozed, so the card takes its place in Next up back while the step that took it still holds it; this
        // runs before the page takes the state that lists the card again.
        const behind = sent.was ? sent.was.behind : null;
        const holding = drawn(ui.state).timer?.step_id === behind
          || (selectedItem() === null && ui.queueFirst?.id === behind && stepHoldsNext(ui.queueFirst));
        if (behind !== null && holding) setTimeout(() => takePlaceBack(id, behind, null));
        toast(`Not snoozed: ${entry.reason}`, false, { label: "Other time…", run: () => snoozeInWords(sent.card, entry.words) }, tip);
      }
    }
  }

  // The time a snooze in the user's words runs until: the one Cockpit read from them once it has, the stand-in before.
  function readUntil(id, read, standIn) {
    const entry = (ui.state.flashcards.snooze_reads || {})[id];
    return read.id && entry?.id === read.id && entry.status === "read" ? entry.until : standIn;
  }

  // The cards that need a microphone leave at once with a No mic hold and may come back once it ends; `saved` says
  // Cockpit took the press. With no such card due nothing is held: a held tag starts the count to the next card again.
  function micHeld(held, saved) {
    const due = (ui.state.flashcards?.cards || []).some((card) => (card.tags || []).some((tag) => under(tag, MIC_TAG)));
    if (held && due) heldTags.set(MIC_TAG, saved ? Date.now() : null);
    else heldTags.delete(MIC_TAG);
  }

  // The user has no microphone until `until` (SPEC VIEW-38). A card not marked as needing one gets the mark.
  async function noMic(until) {
    const was = shown;
    if (!was) return;
    const { card } = was;
    const marked = (card.tags || []).includes(MIC_TAG);
    const earlier = drawn(ui.state).no_mic?.until || null;
    if (wanted === card.id) wanted = null;
    micHeld(true, false);
    settled.set(card.id, null);
    was.leftAt = Date.now();
    shown = null;
    Motion.fromTop();
    const send = (iso, needs_mic) => optimistic(noMicChange(iso, null, null),
      () => sendNoMic("/api/flashcards/no-mic", { card_id: card.id, until: iso, needs_mic }), null);
    try {
      await send(isoUtc(until), true);
      micHeld(true, true);
      settled.set(card.id, Date.now());
      keep(was);
      toast(`No mic until ${when(until)}`, false, { label: "Undo", run: () => {
        const back = stillAhead(earlier);
        micHeld(back !== null, false);
        return bringBack(card.id, was.behind, was, () => send(back, marked).then(() => micHeld(back !== null, true)), {});
      } });
    } catch (error) {
      micHeld(false, true);
      settled.delete(card.id);
      if (!shown) shown = was;
      else keep(was);
      toast(`No mic not set: ${error.message}`, true);
      safeRender();
    }
  }

  async function snoozeTag(tag, until) {
    const was = shown;
    if (!was) return;
    const { card } = was;
    const name = tagName(tag);
    if (wanted === card.id) wanted = null;
    heldTags.set(tag, null);
    const mine = { tag, until: until.toISOString(), savedAt: null };
    tagSnoozes.set(tag, mine);
    was.leftAt = Date.now();
    shown = null;
    Motion.fromTop();
    redrawCard();
    try {
      mine.saving = api("POST", "/api/flashcards/snooze-tag", { tag, until: mine.until, ends: null });
      await mine.saving;
      heldTags.set(tag, Date.now());
      mine.savedAt = Date.now();
      keep(was);
      toast(`${name} cards snoozed until ${when(until)}`, false, { label: "Undo",
        run: () => unsnoozeTag(tag, mine.until, card.id, was) });
    } catch (error) {
      heldTags.delete(tag);
      if (tagSnoozes.get(tag) === mine) tagSnoozes.delete(tag);
      if (!shown) shown = was;
      else keep(was);
      toast(`Couldn't snooze the ${name} cards: ${error.message}`, true);
      safeRender();
    }
  }

  async function snoozeDeck(until) {
    const was = shown;
    if (!was) return;
    const { card } = was;
    const name = deckName(card.deck);
    if (wanted === card.id) wanted = null;
    heldDecks.set(card.deck, null);
    const mine = { deck: card.deck, until: until.toISOString(), savedAt: null };
    deckSnoozes.set(card.deck, mine);
    was.leftAt = Date.now();
    shown = null;
    Motion.fromTop();
    redrawCard();
    try {
      mine.saving = api("POST", "/api/flashcards/snooze-deck", { deck: card.deck, until: mine.until, ends: null });
      await mine.saving;
      heldDecks.set(card.deck, Date.now());
      mine.savedAt = Date.now();
      keep(was);
      toast(`${name} cards snoozed until ${when(until)}`, false, { label: "Undo",
        run: () => unsnoozeDeck(card.deck, mine.until, card.id, was) });
    } catch (error) {
      heldDecks.delete(card.deck);
      if (deckSnoozes.get(card.deck) === mine) deckSnoozes.delete(card.deck);
      if (!shown) shown = was;
      else keep(was);
      toast(`Couldn't snooze the ${name} cards: ${error.message}`, true);
      safeRender();
    }
  }

  async function dropCard() {
    const was = shown;
    if (!was) return;
    const { card } = was;
    settled.set(card.id, null);
    was.leftAt = Date.now();
    shown = null;
    Motion.fromTop();
    redrawCard();
    if (!await afterUndo(card.id)) return;
    try {
      await api("POST", "/api/flashcards/drop", { card_id: card.id, dropped: true });
      settled.set(card.id, Date.now());
      keep(was);
      toast(`Dropped: ${frontWords(card, 40)}`, false, { label: "Undo", run: () => bringBack(card.id, was.behind, was, "/api/flashcards/drop", { card_id: card.id, dropped: false }) });
    } catch (error) {
      settled.delete(card.id);
      if (!shown) shown = was;
      else keep(was);
      toast(`Couldn't drop the card: ${error.message}`, true);
      safeRender();
    }
  }

  // A typed snooze's read may have moved it from `ends` since this page last looked, so the wake names the read too:
  // `readId()` gives its id when the wake goes out, null for a snooze at a fixed time, so an Undo ends only its own
  // snooze. `was` is the card as it left Next up, for Undo in a notice; null for a row in Waiting.
  function unsnooze(id, ends, readId, was) {
    wordReads.delete(id);
    return endSnooze(snoozes, id, ends, () => {
      const read = readId();
      return bringBack(id, was?.behind ?? null, was, "/api/flashcards/snooze",
        { card_id: id, until: null, ends, ...(read && { read_id: read }) });
    });
  }

  // A row in Waiting ends the snooze the card has: the read this page sent, once saved, or the one Cockpit lists.
  function wakeCard(id, ends) {
    const read = wordReads.get(id);
    return unsnooze(id, ends, () => read?.id ?? (ui.state.flashcards.snooze_reads || {})[id]?.id, null);
  }

  function unsnoozeDeck(deck, ends, id, was) {
    return endSnooze(deckSnoozes, deck, ends,
      () => bringBack(id, was?.behind ?? null, was, "/api/flashcards/snooze-deck", { deck, until: null, ends }));
  }

  function unsnoozeTag(tag, ends, id, was) {
    return endSnooze(tagSnoozes, tag, ends,
      () => bringBack(id, was?.behind ?? null, was, "/api/flashcards/snooze-tag", { tag, until: null, ends }));
  }

  // A card waiting for its change, brought back from Waiting as it stands. Its Send may still be on its way.
  async function endHold(id, askedAt) {
    const before = holds.get(id);
    const mine = { asked_at: null, savedAt: null };
    holds.set(id, mine);
    renderAfterPress();
    const saved = before?.asked_at !== askedAt || await before.saving.then(() => true, () => false);
    if (saved && await bringBack(id, null, null, "/api/flashcards/end-hold", { card_id: id })) mine.savedAt = Date.now();
    else if (holds.get(id) === mine) {
      if (saved && before) holds.set(id, before);
      else holds.delete(id);
      safeRender();
    }
  }

  // Waiting can show a snooze before the save finishes. Let that save reach Cockpit before ending it.
  async function endSnooze(entries, key, ends, wake) {
    const before = entries.get(key);
    const mine = { until: null, savedAt: null };
    entries.set(key, mine);
    renderAfterPress();
    const saved = before?.until !== ends || await before.saving.then(() => true, () => false);
    if (saved && await wake()) mine.savedAt = Date.now();
    else if (entries.get(key) === mine) {
      if (saved && before) entries.set(key, before);
      else entries.delete(key);
      safeRender();
    }
  }

  // Undo of a rating, a Drop or a snooze, and a snoozed card's, deck's or tag's row in Waiting. `behind` is the step the
  // card stood in front of, whose timer started when the card left. `was` is the card as it left Next up: Undo in a
  // notice shows it again at once, its answer showing if it did, while Cockpit saves the Undo. A row in Waiting passes
  // null, and its card shows once Cockpit took it. `path` is where `body` goes, or a function that saves the Undo.
  // Whether Cockpit took it.
  function bringBack(id, behind, was, path, body) {
    const back = was && { ...was, look: null, leftAt: null, shownAt: was.shownAt + Date.now() - was.leftAt,
      revealedAt: was.revealedAt === null ? null : was.revealedAt + Date.now() - was.leftAt };
    if (back) placeBack(id, behind, body, back);
    const saving = (typeof path === "function" ? path() : api("POST", path, body)).then(() => {
      if (back) wantedAt = Date.now();
      else placeBack(id, behind, body, null);
      refresh();
      return true;
    }, (error) => {
      if (back && wanted === id) wanted = null;
      // Cockpit kept the rating, snooze or drop, so the card stays out until a board read from now on shows it.
      if (back) settled.set(id, Date.now());
      toast(`Couldn't bring the ${"deck" in body ? "deck" : "tag" in body ? "tag" : "card"} back: ${error.message}`, true);
      // The card leaves Next up again at once, as after a press; a board read with nothing new would not redraw it.
      if (back && shown === back) {
        shown = null;
        keep(back);
        renderAfterPress();
      }
      refresh();
      return false;
    });
    if (back) {
      bringing.set(id, saving);
      saving.then(() => { if (bringing.get(id) === saving) bringing.delete(id); });
    }
    return saving;
  }

  function placeBack(id, behind, body, back) {
    settled.delete(id);
    if ("deck" in body) heldDecks.delete(body.deck);
    if ("tag" in body) heldTags.delete(body.tag);
    takePlaceBack(id, behind, back);
  }

  // Show card `id` in Next up again, in front of `behind`, the step that took its place. `back` is the card as it left,
  // shown at once while Cockpit saves the Undo; with null the card shows once Cockpit lists it. `id` is null for a deck
  // or tag brought back from Waiting.
  function takePlaceBack(id, behind, back) {
    // Back to back, another card took this one's place; it gives the place back.
    if (id !== null && shown && shown.card.id !== id) {
      keep(shown);
      shown = null;
    }
    if (back && !shown) {
      shown = back;
      drafts.delete(id);
    }
    wanted = id;
    waking = id === null;
    wantedAt = back ? Infinity : Date.now();
    // The step that took Next up gives the card its place back.
    if (drawn(ui.state).timer?.step_id === behind) ui.placed.delete(behind);
    // The card shows as its Inbox row picks it (sidebar.js `flashcardRow`): ahead of a step the user opened, and taking
    // the timer along (TRACK-8). A deck or tag woken from Waiting names no card: its next card comes first.
    showOnCard(null, null, id ?? true, null);
  }

  // What Waiting lists for the flashcards (sidebar.js `snoozedCardRow`): cards, decks, tags, and all cards snoozed
  // together.
  function snoozedCards(state) {
    const board = state.flashcards;
    if (!board) return [];
    forgetSaved();
    const now = serverNow();
    const current = (saved, changes, key) => {
      const listed = new Map((saved || []).map((entry) => [entry[key], entry]));
      for (const [name, entry] of changes) {
        if (entry.until === null) listed.delete(name);
        else listed.set(name, entry);
      }
      return [...listed.values()].filter((entry) => Date.parse(entry.until) > now);
    };
    const rows = current(board.snoozed, snoozes, "id").map((card) => ({
      key: card.id, title: cardHtml("", card.front).textContent.trim().replace(/\s+/g, " "),
      about: `${deckName(card.deck)} flashcard`, until: card.until, reading: Boolean(card.reading), mark: svg(MARK),
      wake: () => wakeCard(card.id, card.until),
    }));
    // A card waiting for its change sorts by when it was asked, ahead of the snoozes.
    const held = new Map((board.held || []).map((entry) => [entry.id, entry]));
    for (const [id, entry] of holds) {
      if (entry.asked_at === null) held.delete(id);
      else held.set(id, entry);
    }
    for (const card of held.values()) {
      rows.push({ key: card.id, title: cardHtml("", card.front).textContent.trim().replace(/\s+/g, " "),
        about: `${deckName(card.deck)} flashcard`, until: card.asked_at, held: true, mark: svg(MARK),
        wake: () => endHold(card.id, card.asked_at) });
    }
    for (const { deck, until } of current(board.snoozed_decks, deckSnoozes, "deck")) {
      const title = `${deckName(deck)} cards`;
      rows.push({ key: `deck:${deck}`, title, about: "Flashcard deck", until, mark: svg(MARK),
        wake: () => unsnoozeDeck(deck, until, null, null) });
    }
    for (const { tag, until } of current(board.snoozed_tags, tagSnoozes, "tag")) {
      rows.push({ key: `tag:${tag}`, title: `${tagName(tag)} cards`, about: "Flashcard tag", until, mark: svg(TAG),
        wake: () => unsnoozeTag(tag, until, null, null) });
    }
    const until = pausedUntil(board, now);
    if (until) {
      rows.push({ key: "all", title: "All flashcards", about: "All flashcards", until: until.toISOString(), mark: svg(MARK),
        wake: () => choose({ ...settings(board), paused_until: null }) });
    }
    return rows;
  }

  const EDITING = "input, textarea, select, [contenteditable]:not([contenteditable='false']), [role='textbox'], .inbox-grip, [data-arrow-keys]";

  // Before the page's own keys (keyboard.js), while the card shows in Next up and nothing else has the keyboard.
  window.addEventListener("keydown", (event) => {
    if (!shown || !document.getElementById("next")?.contains(shown.el)) return;
    // An opened view (center.js) covers Next up, so the card's keys wait until it closes, as keyboard.js's R and T do.
    if (document.documentElement.classList.contains("center-open")) return;
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey || event.repeat) return;
    if (event.target.closest?.(EDITING) || document.querySelector("dialog[open], [role='dialog']:not([hidden]), details.menu[open]")) return;
    if (!document.getElementById("lightbox")?.hidden || window.getSelection()?.toString()) return;
    // The second key of a G chord belongs to keyboard.js.
    if (document.querySelector(".go-hint:not([hidden])")) return;
    // As for a step (app.js, VIEW-3), the card's keys act only while Next up is on screen.
    const next = document.getElementById("next").getBoundingClientRect();
    if (next.bottom <= document.getElementById("header").getBoundingClientRect().bottom || next.top >= window.innerHeight) return;
    const revealed = shown.revealedAt !== null;
    const key = event.key.toLowerCase();
    if (shown.asks) {
      // The card's other keys wait for the choice; only X stops new cards for today, so Drop's D, pressed by habit,
      // never decides it.
      if (![" ", "w", "z", "e", "r", "c", "1", "2", "3", "4", "x", "d"].includes(key)) return;
      if (key === " " && event.target.closest?.("button, a, summary")) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (key === "x") enoughToday();
      return;
    }
    // Space on a focused control presses that control, but the card's own Inbox row, just clicked, has nothing left to do.
    if (key === " " && event.target.closest?.("button, a, summary")
      && event.target.closest("#sidebar li[data-card]")?.dataset.card !== shown.card.id) return;
    let act = null;
    if (key === " " && !revealed) act = reveal;
    else if (key === "w" && !revealed) act = focusAnswer;
    // A step's keys work on the card too (keyboard.js): E, which closes a step, rates Good, X, which dismisses it,
    // drops the card, and R, which opens its reply box, opens Ask for a change. D and C stay as they were.
    else if (key === "z") { const { card } = shown; act = () => snoozeCard(card, new Date(serverNow().getTime() + SNOOZE_KEY_MS), null); }
    else if (revealed && /^[1-4]$/.test(key)) act = () => rate(Number(key));
    else if (revealed && key === "e") act = () => rate(3);
    else if (key === "x" || key === "d") act = dropCard;
    else if (revealed && (key === "r" || key === "c")) act = openAsk;
    if (!act) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    act();
  }, true);

  const before = window.cockpitPart || {};
  window.cockpitPart = { ...before, nextCard, inboxCards, pickCard, pickedRow, putBack, cardComing, snoozedCards, micHeld,
    notice: (state) => { before.notice?.(state); noticeReads(state); } };
})();
