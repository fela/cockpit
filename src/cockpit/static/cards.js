"use strict";

// The Cards page (FLASH-22): every flashcard by deck, and the decks and tags set to come less often (FLASH-27). Each
// change shows at once, saves in the background and offers Undo beside what changed.
(() => {
  const DAY = 86400000;
  const SHOWN = 8;
  const UNDO_MS = 10000;
  const BIN = `<svg class="icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5"/></svg>`;
  const icon = (name) => window.Icons.icon(name).outerHTML;
  const $decks = document.getElementById("decks");
  const $q = document.getElementById("q");
  const pop = document.getElementById("pop");

  let data = null;
  let cards = [];
  let roots = new Map();
  const ui = {
    open: new Set(), picked: new Map(), openCard: null, showAll: new Set(), showDropped: new Set(), moreChips: new Set(),
    query: "", recent: null,
  };

  async function read(path) { return replyData(await readThroughRestart(path, { credentials: "same-origin" })); }
  async function write(path, method, body) {
    return replyData(await sendAction(path, { method, credentials: "same-origin",
      headers: { "content-type": "application/json" }, body: JSON.stringify(body) }, 30e3, null));
  }

  function esc(text) { return text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]); }
  function textOf(html) {
    const box = document.createElement("template");
    box.innerHTML = html;
    return box.content.textContent.replace(/\s+/g, " ").trim();
  }
  function marked(text, query) {
    const at = query ? text.toLowerCase().indexOf(query) : -1;
    if (at < 0) return esc(text);
    return `${esc(text.slice(0, at))}<mark>${esc(text.slice(at, at + query.length))}</mark>${esc(text.slice(at + query.length))}`;
  }
  function deckName(deck) {
    const name = deck.split("-").map((word) => (word.length <= 2 ? word.toUpperCase() : word)).join(" ");
    return name[0].toUpperCase() + name.slice(1);
  }
  const tagWord = (tag) => { const last = tag.split("::").pop(); return last.replace(/-/g, " "); };
  const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  // Times in this device's zone; a review day starts at Cockpit's day start, as day_ends gives it.
  const dayName = (t) => new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short" }).format(t).replace(",", "");
  const clock = (t) => new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" }).format(t);
  const ends = () => data.day_ends.map(Date.parse);
  function reviewDay(t) {
    const all = ends();
    const day = all.findIndex((end) => t < end);
    return day >= 0 ? day : 7 + Math.floor((t - all[6]) / DAY);
  }
  function dayStart(day) { const all = ends(); return day <= 7 ? all[day - 1] : all[6] + (day - 7) * DAY; }
  const dayWords = (day) => (day === 0 ? "today" : day === 1 ? "tomorrow" : dayName(dayStart(day)));
  function untilWords(t) {
    const words = dayWords(reviewDay(t));
    return clock(t) === clock(ends()[0]) ? words : `${words} ${clock(t)}`;
  }
  function dueWords(t) {
    if (t <= Date.now()) return "Due now";
    const day = reviewDay(t);
    if (day <= 1) return `${dayWords(day)} ${clock(t)}`;
    if (day < 14) return `in ${day} days`;
    if (day < 60) return `in ${Math.round(day / 7)} weeks`;
    return `in ${Math.round(day / 30)} months`;
  }
  const TIMES = [["Rest of today", 0], ["3 days", 2], ["1 week", 6]];

  // Tags: grouped beneath the deck's own root, the part every one of its tags shares.
  function rootOf(deck) {
    const tags = cards.filter((card) => card.deck === deck).flatMap((card) => card.tags).map((tag) => tag.split("::"));
    if (!tags.length) return "";
    const most = Math.min(...tags.map((parts) => parts.length)) - 1;
    let depth = 0;
    while (depth < most && tags.every((parts) => parts[depth] === tags[0][depth])) depth += 1;
    return tags[0].slice(0, depth).join("::");
  }
  function groupsOf(deck, parent) {
    const root = parent ?? roots.get(deck);
    const depth = root ? root.split("::").length + 1 : 1;
    const counts = new Map();
    for (const card of cards) {
      if (card.deck !== deck || card.status === "dropped") continue;
      const seen = new Set();
      for (const tag of card.tags) {
        if (root && !tag.startsWith(`${root}::`)) continue;
        const group = tag.split("::").slice(0, depth).join("::");
        if (!seen.has(group)) { seen.add(group); counts.set(group, (counts.get(group) || 0) + 1); }
      }
    }
    return [...counts].sort((a, b) => tagWord(a[0]).localeCompare(tagWord(b[0])));
  }
  const inGroup = (card, group) => card.allTags.some((tag) => tag === group || tag.startsWith(`${group}::`));
  const live = (at) => (at && Date.parse(at) > Date.now() ? at : null);

  // What a card is now, with every snooze over it counted.
  function snoozedUntil(card) {
    const all = [card.snoozed_until, data.deck_snoozes[card.deck],
      ...Object.entries(data.tag_snoozes).filter(([tag]) => inGroup(card, tag)).map(([, at]) => at)].filter(live);
    return all.length ? Math.max(...all.map(Date.parse)) : null;
  }
  // When each waiting new card arrives: the limited decks' new cards take the days' slots in Cockpit's order, leaving
  // out the ones paused or snoozed here since. One brought back here since, or not out yet, comes after them.
  const waits = (card) => card.status === "active" && card.state === null && !snoozedUntil(card);
  function arrivals() {
    const at = new Map();
    for (const card of cards) {
      if (waits(card) && (!card.new || data.unlimited_decks.includes(card.deck))) at.set(card.id, { day: 0, n: -1 });
    }
    const later = cards.filter((card) => waits(card) && !at.has(card.id) && !data.new_order.includes(card.id))
      .sort((a, b) => a.created.localeCompare(b.created) || a.id.localeCompare(b.id));
    let n = 0;
    for (const card of [...data.new_order.map(byId), ...later]) {
      if (!card || !waits(card)) continue;
      at.set(card.id, { day: n < data.new_left ? 0 : 1 + Math.floor((n - data.new_left) / data.new_per_day), n });
      n += 1;
    }
    return at;
  }
  // Less often (FLASH-27): set on the deck, on the tag, or on a tag above it.
  const lessOwn = (kind, name) => data.less[`${kind}s`].includes(name);
  const lessAbove = (tag) => data.less.tags.find((held) => held !== tag && tag.startsWith(`${held}::`)) || null;
  function stateOf(card, arrive) {
    if (card.status === "dropped") return { key: "dropped", word: "Dropped", when: "", rank: 5, at: 0 };
    if (card.status === "suspended") return { key: "paused", word: "Paused", when: "", rank: 4, at: 0 };
    const until = snoozedUntil(card);
    if (until) return { key: "snoozed", word: "Snoozed", when: `until ${untilWords(until)}`, rank: 3, at: until };
    if (card.state === null) {
      const { day, n } = arrive.get(card.id);
      // Past today's new cards, the day is a forecast at the default pace: the user may take more today (FLASH-26).
      return { key: "new", word: "New", when: day === 0 ? "today" : `likely ${dayWords(day)}`, rank: 2, at: n };
    }
    const due = Date.parse(card.state.dueAt);
    const now = due <= Date.now();
    const known = card.state.state === 2;
    return { key: known ? "known" : "learning", word: known ? "Known" : "Learning", when: dueWords(due), now, rank: now ? 0 : 1, at: due };
  }
  // A deck's cards in the order Next up takes them: due now (most overdue first), coming up, new, snoozed, paused.
  // The card just changed keeps the place it had when pressed while its Undo shows, so the Undo stays where the eyes are.
  function sorted(list, arrive) {
    const placed = (card) => (ui.recent?.place && ui.recent.key === `card:${card.id}` ? ui.recent.place : null);
    return list.map((card) => { const st = stateOf(card, arrive); return { card, st, by: placed(card) || st }; })
      .sort((a, b) => a.by.rank - b.by.rank || a.by.at - b.by.at || a.card.created.localeCompare(b.card.created));
  }

  // Saving. A change shows at once; after 1 s unconfirmed its place pulses, for at least 500 ms, then glows once saved.
  // A refused change reloads what Cockpit has and says so where it was made, with Try again.
  const pending = new Map();
  const latest = new Map();
  let edits = 0;
  let reloadWanted = false;
  let reads = 0;
  function begin(key) {
    const entry = pending.get(key) || { count: 0, from: 0, timer: 0 };
    entry.count += 1;
    if (!entry.from && !entry.timer) entry.timer = setTimeout(() => { entry.timer = 0; entry.from = Date.now(); paint(); }, 1000);
    pending.set(key, entry);
  }
  function settle(key, saved) {
    const entry = pending.get(key);
    entry.count -= 1;
    if (entry.count) return;
    clearTimeout(entry.timer);
    const end = () => {
      if (pending.get(key) !== entry || entry.count) return;
      pending.delete(key);
      paint();
      if (entry.from && saved) glow(key);
      if (!pending.size && reloadWanted) load();
    };
    if (entry.from) setTimeout(end, Math.max(0, entry.from + 500 - Date.now()));
    else end();
  }
  function paint() {
    for (const el of $decks.querySelectorAll("[data-save]")) {
      const slow = Boolean(pending.get(el.dataset.save)?.from);
      el.classList.toggle("saving", slow);
      if (slow) el.title = "Saving…";
      else el.removeAttribute("title");
    }
  }
  function glow(key) {
    const el = $decks.querySelector(`[data-save="${CSS.escape(key)}"]`);
    if (!el) return;
    el.classList.add("saved");
    el.addEventListener("animationend", () => el.classList.remove("saved"), { once: true });
  }
  let recentTimer = 0;
  function note(recent) {
    clearTimeout(recentTimer);
    ui.recent = recent;
    if (recent && !recent.error) recentTimer = setTimeout(() => { ui.recent = null; render(); }, UNDO_MS);
  }
  function noteFor(key) {
    const recent = ui.recent;
    if (!recent || recent.key !== key) return "";
    const button = recent.error ? `<button type="button" data-act="retry">Try again</button>`
      : recent.undo ? `<button type="button" data-act="undo">Undo</button>` : "";
    return `<span class="done-note${recent.error ? " error" : ""}" role="status">${esc(recent.words)}${button}</span>`;
  }
  // `make` reads the page's current data when called, so Undo and Try again work from what is there then.
  function act(make, { undoing }) {
    const step = make();
    const card = cards.find((one) => step.key === `card:${one.id}`);
    const place = card ? stateOf(card, arrivals()) : null;
    step.apply();
    note(undoing ? null : { key: step.key, words: step.words, undo: step.undo, place });
    render(step.view);
    const edit = ++edits;
    latest.set(step.key, edit);
    begin(step.key);
    // Each change moves cards in or out of the mix, and the new cards' days follow the mix, which only Cockpit works out.
    step.send().then(() => { reloadWanted = true; settle(step.key, true); }, (error) => {
      settle(step.key, false);
      if (latest.get(step.key) === edit) {
        note({ key: step.key, words: `Couldn't save: ${error.message}`, retry: make, error: true });
      }
      load();
    });
  }

  // Changes.
  // Each press gets a later time than the one before, also when the clock repeats or steps back.
  let lastAt = 0;
  function lessStep(kind, name, less) {
    const at = lastAt = Math.max(Date.now(), lastAt + 1);
    const list = () => data.less[`${kind}s`];
    return {
      key: `${kind}:${name}`,
      words: less ? "Comes less often" : "Back to normal",
      view: { flash: "[data-arrive]" },
      apply: () => { data.less[`${kind}s`] = less ? [...list(), name].sort() : list().filter((one) => one !== name); },
      send: () => write("/api/flashcards/less", "PUT", { kind, name, less, at }),
      undo: () => lessStep(kind, name, !less),
    };
  }
  // A deck's or tag's snooze: `until` snoozes, null brings the cards back now.
  function snoozeStep(kind, name, until) {
    const held = kind === "deck" ? data.deck_snoozes : data.tag_snoozes;
    const was = live(held[name]);
    return {
      key: `${kind}:${name}`,
      words: until ? `Snoozed until ${untilWords(Date.parse(until))}` : "Unsnoozed",
      view: { flash: "[data-arrive]" },
      apply: () => { if (until) held[name] = until; else delete held[name]; },
      send: () => write(`/api/flashcards/snooze-${kind}`, "POST", { [kind]: name, until, ends: until ? null : was }),
      undo: () => snoozeStep(kind, name, until ? null : was),
    };
  }
  function cardSnoozeStep(card, until) {
    const was = live(card.snoozed_until);
    return {
      key: `card:${card.id}`,
      words: until ? `Snoozed until ${untilWords(Date.parse(until))}` : "Unsnoozed",
      view: { flash: "[data-arrive]" },
      apply: () => { card.snoozed_until = until; },
      send: () => write("/api/flashcards/snooze", "POST", { card_id: card.id, until, ends: until ? null : was }),
      undo: () => cardSnoozeStep(byId(card.id), until ? null : was),
    };
  }
  const STATUS_WORDS = { suspended: "Paused", dropped: "Dropped" };
  function statusStep(card, status) {
    const was = card.status;
    return {
      key: `card:${card.id}`,
      words: status === "active" ? (was === "dropped" ? "Brought back" : "Resumed") : STATUS_WORDS[status],
      view: { flash: "[data-arrive]" },
      apply: () => { card.status = status; },
      send: () => write("/api/flashcards/status", "POST", { card_id: card.id, was, status }),
      undo: () => statusStep(byId(card.id), was),
    };
  }
  const byId = (id) => cards.find((card) => card.id === id);

  // Drawing the decks, by name: Next up gives each its turns, so the page has no order of its own to show.
  const decksOf = (list) => [...new Set(list.map((card) => card.deck))].sort((a, b) => deckName(a).localeCompare(deckName(b)));
  function counts(deck, arrive) {
    const own = cards.filter((card) => card.deck === deck);
    const states = own.map((card) => stateOf(card, arrive));
    const count = (key) => states.filter((st) => st.key === key).length;
    const due = states.filter((st) => st.now).length;
    const fresh = own.filter((card) => card.status === "active" && card.state === null && !snoozedUntil(card));
    const parts = [];
    if (due) parts.push(`<span class="due"><b>${due}</b> due now</span>`);
    if (count("learning")) parts.push(`<span><b>${count("learning")}</b> learning</span>`);
    if (fresh.length) {
      if (data.unlimited_decks.includes(deck)) parts.push(`<span><b>${fresh.length}</b> new, no daily limit</span>`);
      else {
        const last = Math.max(...fresh.map((card) => arrive.get(card.id).day));
        parts.push(`<span data-arrive><b>${fresh.length}</b> new ${last === 0 ? "today" : `until about ${dayWords(last)}`}</span>`);
      }
    }
    for (const [key, word] of [["known", "known"], ["snoozed", "snoozed"], ["paused", "paused"]]) {
      if (count(key)) parts.push(`<span><b>${count(key)}</b> ${word}</span>`);
    }
    return parts.join(", ");
  }

  function rowHtml({ card, st }, query) {
    const open = ui.openCard === card.id;
    const stIcon = st.key === "paused" ? icon("pause") : st.key === "snoozed" ? icon("clock") : st.key === "dropped" ? BIN : "";
    const done = noteFor(`card:${card.id}`);
    const tags = card.tags.map(tagWord).join(", ");
    return `<li class="${open ? "open" : ""} ${["paused", "dropped", "snoozed"].includes(st.key) ? "dim" : ""}" data-card="${esc(card.id)}">
      <div class="row" data-save="card:${esc(card.id)}">
        <span class="row-open" data-act="card" role="button" tabindex="-1">
          <span class="front-line" tabindex="0" role="button" aria-expanded="${open}" data-act="card" data-k="card:${esc(card.id)}">${open ? card.front : marked(card.frontText, query)}</span>
          ${done || `<span class="st st-${st.key}" data-act="card">${stIcon}<span class="dot"></span>${st.word}</span>
          <span class="when${st.now ? " now" : ""}" data-act="card">${esc(st.when)}</span>`}
        </span>
        <button type="button" class="key quiet sq row-menu" data-act="card-menu" data-k="menu:${esc(card.id)}" aria-haspopup="menu" aria-expanded="false" title="Snooze, pause or drop" aria-label="Snooze, pause or drop">${icon("more")}</button>
      </div>
      ${open ? `<div class="card-open">
        <div class="fold"></div>
        <div class="fc-back">${card.back}</div>
        ${card.explanation ? `<div class="fc-why">${card.explanation}</div>` : ""}
        ${tags ? `<div class="tags">${esc(tags)}</div>` : ""}
      </div>` : ""}
    </li>`;
  }

  function chipHtml(deck, group, count, picked, extra) {
    const until = live(data.tag_snoozes[group]);
    const less = lessOwn("tag", group) || lessAbove(group);
    const title = [until && `Snoozed until ${untilWords(Date.parse(until))}`, less && "Comes less often"].filter(Boolean).join(". ");
    return `<li${extra ? ` class="extra"` : ""}><button type="button" class="chip" data-act="group" data-deck="${esc(deck)}" data-group="${esc(group)}" data-k="group:${esc(group)}" aria-pressed="${picked}"${title ? ` title="${esc(title)}"` : ""}>${until ? icon("clock") : ""}${less ? icon("bars-low") : ""}${esc(tagWord(group))}<span>${count}</span></button></li>`;
  }

  // `cover` names the deck or tag above that already makes these cards come less often, or is null.
  function lessButton(kind, name, label) {
    const on = lessOwn(kind, name);
    const what = kind === "deck" ? `all ${deckName(name)} cards` : `${tagWord(name)} cards`;
    const title = on ? `${cap(what)} come less often. Press to show them as often as the rest`
      : `Show ${what} less often: about a third as many turns`;
    return `<button type="button" class="key quiet-phone" data-act="less" data-kind="${kind}" data-name="${esc(name)}" data-k="less:${kind}:${esc(name)}" aria-pressed="${on}" aria-label="${esc(label)}" title="${esc(title)}">${icon("bars-low")}<span class="wide">${esc(label)}</span></button>`;
  }

  function groupLine(deck, picked, list, rows) {
    const until = live(data.tag_snoozes[picked]);
    const due = rows.filter((row) => row.st.now).length;
    const done = noteFor(`tag:${picked}`);
    const above = lessAbove(picked);
    const cover = lessOwn("deck", deck) ? deckName(deck) : above ? tagWord(above) : null;
    const less = cover ? `<span class="snoozed-line less-line">${icon("bars-low")}Less often with ${esc(cover)}</span>`
      : lessButton("tag", picked, "Less often");
    const control = done || less + (until
      ? `<span class="snoozed-line">${icon("clock")}Snoozed until ${esc(untilWords(Date.parse(until)))}</span><button type="button" class="key" data-act="tag-unsnooze" data-group="${esc(picked)}" data-k="tunsnooze:${esc(picked)}">Unsnooze</button>`
      : `<button type="button" class="key" data-act="tag-menu" data-group="${esc(picked)}" data-k="tsnooze:${esc(picked)}" aria-haspopup="menu" aria-expanded="false">${icon("clock")}Snooze ${esc(tagWord(picked))}</button>`);
    return `<div class="group-line" data-save="tag:${esc(picked)}"><span class="what"><b>${esc(cap(tagWord(picked)))}</b>: ${plural(list.length, "card")}${due ? `, ${due} due now` : ""}</span>${control}</div>`;
  }

  function deckHtml(deck, arrive) {
    const query = ui.query.trim().toLowerCase();
    const picked = ui.picked.get(deck) || null;
    const all = cards.filter((card) => card.deck === deck);
    const dropped = all.filter((card) => card.status === "dropped").length;
    // The card just changed stays in its place while its Undo or Try again shows.
    const noted = (card) => ui.recent?.key === `card:${card.id}`;
    let list = all.filter((card) => card.status !== "dropped" || ui.showDropped.has(deck) || noted(card));
    if (query) list = list.filter((card) => card.plain.includes(query));
    else if (picked) list = list.filter((card) => inGroup(card, picked));
    const open = query ? list.length > 0 : ui.open.has(deck);
    const rows = sorted(list, arrive);
    const showAll = query || ui.showAll.has(`${deck}:${picked}`);
    const shown = showAll ? rows : rows.filter((row, place) => place < SHOWN || noted(row.card));
    const name = deckName(deck);
    const until = live(data.deck_snoozes[deck]);
    const done = noteFor(`deck:${deck}`);
    const state = done || (until ? `<span class="snoozed-line">${icon("clock")}Snoozed until ${esc(untilWords(Date.parse(until)))}</span><button type="button" class="key" data-act="deck-unsnooze" data-deck="${esc(deck)}" data-k="unsnooze:${esc(deck)}">Unsnooze</button>` : "");
    const tools = `${state ? `<div class="deck-state">${state}</div>` : ""}<div class="tools">
      ${lessButton("deck", deck, "Less often")}
      ${until ? "" : `<button type="button" class="key quiet-phone" data-act="deck-menu" data-deck="${esc(deck)}" data-k="snooze:${esc(deck)}" aria-haspopup="menu" aria-expanded="false" title="Snooze all ${esc(name)} cards">${icon("clock")}<span class="wide">Snooze</span></button>`}
    </div>`;

    let body = "";
    if (open) {
      if (!query) {
        const top = groupsOf(deck);
        const topPicked = picked && top.find(([tag]) => picked === tag || picked.startsWith(`${tag}::`));
        const folded = top.length > 3 && !ui.moreChips.has(deck);
        body += `<ul class="groups" aria-label="${esc(name)} tag groups">
          <li><button type="button" class="chip" data-act="group" data-deck="${esc(deck)}" data-group="" data-k="group:${esc(deck)}:all" aria-pressed="${!picked}">All<span>${all.length - dropped}</span></button></li>
          ${top.map(([tag, count], i) => chipHtml(deck, tag, count, picked === tag, folded && i >= 3 && tag !== topPicked?.[0])).join("")}
          ${folded ? `<li class="more-chip"><button type="button" class="chip" data-act="more-chips" data-deck="${esc(deck)}" data-k="more:${esc(deck)}">More<span>${top.length - 3}</span></button></li>` : ""}</ul>`;
        // One more row for each level picked, down to the picked tag's own.
        for (let parent = topPicked?.[0]; parent;) {
          const below = groupsOf(deck, parent);
          if (!below.length) break;
          body += `<ul class="groups sub" aria-label="Within ${esc(tagWord(parent))}">${below.map(([tag, count]) => chipHtml(deck, tag, count, picked === tag, false)).join("")}</ul>`;
          parent = below.find(([tag]) => picked === tag || picked.startsWith(`${tag}::`))?.[0];
        }
        if (picked) body += groupLine(deck, picked, list, rows);
      }
      body += `<ol class="cards">${shown.map((row) => rowHtml(row, query)).join("")}</ol>`;
      if (rows.length > shown.length) body += `<button type="button" class="more" data-act="all" data-deck="${esc(deck)}" data-k="all:${esc(deck)}">Show all ${rows.length}</button>`;
      if (!query && dropped && !picked && (showAll || rows.length <= SHOWN)) {
        body += `<button type="button" class="more" data-act="dropped" data-deck="${esc(deck)}" data-k="dropped:${esc(deck)}">${ui.showDropped.has(deck) ? "Hide" : "Show"} ${dropped} dropped</button>`;
      }
    }
    return `<section class="deck${open ? " open" : ""}" data-deck="${esc(deck)}" aria-label="${esc(name)}">
      <div class="deck-head" data-save="deck:${esc(deck)}">
        <button type="button" class="deck-name" data-act="toggle" data-deck="${esc(deck)}" data-k="toggle:${esc(deck)}" aria-expanded="${open}">${icon("chevron-right")}${esc(name)}${query && !list.length ? `<span class="nomatch">no matches</span>` : ""}</button>
        ${tools}
        <p class="tally">${counts(deck, arrive)}</p>
      </div>
      <div class="deck-body">${body}</div>
    </section>`;
  }

  function render(view) {
    if (!data) return;
    const focusKey = document.activeElement?.dataset?.k;
    const arrive = arrivals();
    $decks.innerHTML = decksOf(cards).map((deck) => deckHtml(deck, arrive)).join("");
    const query = ui.query.trim().toLowerCase();
    const hits = cards.filter((card) => card.plain.includes(query) && (card.status !== "dropped" || ui.showDropped.has(card.deck))).length;
    document.getElementById("find-note").textContent = !query ? ""
      : hits ? `${plural(hits, "card")} with “${ui.query.trim()}”` : `No card has “${ui.query.trim()}”. Try a shorter word`;
    if (focusKey) $decks.querySelector(`[data-k="${CSS.escape(focusKey)}"]`)?.focus({ preventScroll: true });
    if (view?.flash) for (const el of $decks.querySelectorAll(view.flash)) el.classList.add("flash");
    paint();
  }

  // The pop-up menu.
  let popFrom = null;
  function closePop(back) {
    if (pop.hidden) return;
    pop.hidden = true;
    popFrom?.setAttribute("aria-expanded", "false");
    if (back) $decks.querySelector(`[data-k="${CSS.escape(popFrom?.dataset.k || "")}"]`)?.focus({ preventScroll: true });
    popFrom = null;
  }
  function openPop(from, items) {
    if (popFrom === from) { closePop(true); return; }
    closePop(false);
    popFrom = from;
    pop.innerHTML = "";
    for (const item of items) {
      if (item === "-") { pop.append(document.createElement("hr")); continue; }
      if (item.note) { const head = document.createElement("div"); head.className = "note"; head.textContent = item.note; pop.append(head); continue; }
      const button = document.createElement("button");
      button.type = "button";
      button.setAttribute("role", "menuitem");
      button.innerHTML = `${item.icon}<span>${esc(item.label)}</span>${item.until ? `<span class="until">${esc(item.until)}</span>` : ""}`;
      button.addEventListener("click", () => { closePop(false); item.run(); });
      pop.append(button);
    }
    pop.hidden = false;
    from.setAttribute("aria-expanded", "true");
    const box = from.getBoundingClientRect();
    const width = pop.offsetWidth;
    const left = Math.max(8, Math.min(box.right - width, document.documentElement.clientWidth - width - 8));
    const below = box.bottom + 4 + pop.offsetHeight < innerHeight || box.top < pop.offsetHeight + 8;
    pop.style.left = `${left + scrollX}px`;
    pop.style.top = `${(below ? box.bottom + 4 : box.top - 4 - pop.offsetHeight) + scrollY}px`;
    pop.querySelector("button")?.focus({ preventScroll: true });
  }
  const times = (run) => TIMES.map(([label, day]) => ({
    label, until: day ? dayName(ends()[day]) : "", icon: icon("clock"), run: () => run(data.day_ends[day]) }));
  pop.addEventListener("keydown", (event) => {
    const items = [...pop.querySelectorAll("button")];
    const at = items.indexOf(document.activeElement);
    if (event.key === "ArrowDown") { event.preventDefault(); items[(at + 1) % items.length].focus(); }
    if (event.key === "ArrowUp") { event.preventDefault(); items[(at - 1 + items.length) % items.length].focus(); }
  });
  document.addEventListener("click", (event) => { if (!pop.hidden && !pop.contains(event.target) && !popFrom?.contains(event.target)) closePop(false); });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !pop.hidden) closePop(true); });

  function cardMenu(card) {
    const items = [];
    if (card.status === "active") {
      if (live(card.snoozed_until)) items.push({ label: "Unsnooze", icon: icon("clock"), run: () => act(() => cardSnoozeStep(byId(card.id), null), { undoing: false }) });
      else items.push({ note: "Snooze this card" }, ...times((until) => act(() => cardSnoozeStep(byId(card.id), until), { undoing: false })));
      items.push("-", { label: "Pause", icon: icon("pause"), run: () => act(() => statusStep(byId(card.id), "suspended"), { undoing: false }) });
    } else if (card.status === "suspended") {
      items.push({ label: "Resume", icon: icon("play"), run: () => act(() => statusStep(byId(card.id), "active"), { undoing: false }) });
    }
    if (card.status === "dropped") items.push({ label: "Bring back", icon: icon("retry"), run: () => act(() => statusStep(byId(card.id), "active"), { undoing: false }) });
    else items.push({ label: "Drop", icon: BIN, run: () => act(() => statusStep(byId(card.id), "dropped"), { undoing: false }) });
    return items;
  }

  $decks.addEventListener("click", (event) => {
    const el = event.target.closest("[data-act]");
    if (!el) return;
    const deck = el.dataset.deck;
    const act_ = el.dataset.act;
    const change = (make) => act(make, { undoing: false });
    if (act_ === "toggle") { if (ui.open.has(deck)) ui.open.delete(deck); else ui.open.add(deck); render(); }
    else if (act_ === "less") { const { kind, name } = el.dataset; change(() => lessStep(kind, name, !lessOwn(kind, name))); }
    else if (act_ === "deck-menu") openPop(el, [{ note: `Snooze all ${deckName(deck)} cards` }, ...times((until) => change(() => snoozeStep("deck", deck, until)))]);
    else if (act_ === "deck-unsnooze") change(() => snoozeStep("deck", deck, null));
    else if (act_ === "group") { ui.picked.set(deck, el.dataset.group || null); render(); }
    else if (act_ === "tag-menu") { const tag = el.dataset.group; openPop(el, [{ note: `Snooze ${tagWord(tag)} cards` }, ...times((until) => change(() => snoozeStep("tag", tag, until)))]); }
    else if (act_ === "tag-unsnooze") { const tag = el.dataset.group; change(() => snoozeStep("tag", tag, null)); }
    else if (act_ === "more-chips") { ui.moreChips.add(deck); render(); }
    else if (act_ === "all") { ui.showAll.add(`${deck}:${ui.picked.get(deck) || null}`); render(); }
    else if (act_ === "dropped") { if (ui.showDropped.has(deck)) ui.showDropped.delete(deck); else ui.showDropped.add(deck); render(); }
    else if (act_ === "undo") act(ui.recent.undo, { undoing: true });
    else if (act_ === "retry") act(ui.recent.retry, { undoing: false });
    else if (act_ === "card") { const id = el.closest("[data-card]").dataset.card; ui.openCard = ui.openCard === id ? null : id; render(); }
    else if (act_ === "card-menu") openPop(el, cardMenu(byId(el.closest("[data-card]").dataset.card)));
  });
  $decks.addEventListener("keydown", (event) => {
    if ((event.key === "Enter" || event.key === " ") && event.target.matches(".front-line")) { event.preventDefault(); event.target.click(); }
  });
  $q.addEventListener("input", () => { ui.query = $q.value; ui.openCard = null; render(); });

  // Loading. A read waits while a change is on its way, so it never shows the page an older state than the user's.
  function take(fresh) {
    data = fresh;
    cards = fresh.cards.map((card) => {
      const front = textOf(card.front);
      return { ...card, allTags: card.tags, tags: card.tags.filter((tag) => !tag.startsWith("needs::")), frontText: front,
        plain: [front, textOf(card.back), textOf(card.explanation)].join(" ").toLowerCase() };
    });
    roots = new Map([...new Set(cards.map((card) => card.deck))].map((deck) => [deck, rootOf(deck)]));
  }
  async function load() {
    if (pending.size) { reloadWanted = true; return; }
    reloadWanted = false;
    const mine = ++reads;
    let fresh;
    try { fresh = await read("/api/flashcards/cards"); }
    catch (error) {
      if (data) { window.logError("reading the Cards page", error); return; }
      $decks.innerHTML = `<p class="page-note" role="alert">${esc(`Couldn't load the cards: ${error.message}`)}<button type="button" class="key" id="load-again">Try again</button></p>`;
      document.getElementById("load-again").addEventListener("click", () => {
        $decks.innerHTML = `<p class="page-note" role="status">Loading cards…</p>`;
        load();
      });
      return;
    }
    // A later read has started since, so this one may be older than what that one shows.
    if (mine !== reads) return;
    if (pending.size) { reloadWanted = true; return; }
    if (!data && fresh.cards.length) ui.open.add(decksOf(fresh.cards)[0]);
    take(fresh);
    if (!cards.length) { $decks.innerHTML = `<p class="page-note">No flashcards yet. Ask an agent to make some, and they show here by deck</p>`; return; }
    render();
  }
  addEventListener("cockpit:sent-left", () => load());
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") load(); });
  load();
})();
