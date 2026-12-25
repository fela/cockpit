"use strict";

// The model picker (SPEC SESSION-22): one button in a box's line names the model, its effort and its usage when low,
// and opens a dialog with every model, newest first. Its first tab holds the starred models, then, under a line, up to
// three the user is likely to want: picked often and lately, or released lately. A search finds any model; one tab per
// agent lists that agent's models. A star keeps a model on top, and a double click on a star makes it the model new
// sessions start on, drawn in the accent colour. On a phone the first tap on a row shows its efforts and the second
// picks it.
// app.js loads after this script; `h`, `icon`, `api`, `toast`, `ui`, `providerName`, `when` and `drawStartLines` are
// its globals.
const ModelPicker = (() => {
  const EFFORT_WORDS = { low: "low", medium: "medium", high: "high", xhigh: "extra high", max: "max", ultra: "ultra", persistent: "persistent" };
  const DAY_MS = 86_400_000;
  // A release counts like two picks made that day, halving every five days as picks do (store.model_pick_scores).
  const RELEASE_WEIGHT = 2;
  const HALF_LIFE_DAYS = 5;
  const RECOMMENDED = 3;
  const SLOW_SAVE_MS = 1000;
  const MIN_PULSE_MS = 500;
  const STAR_CLICK_MS = 250;
  const PHONE = matchMedia("(max-width: 640px)");

  // The stars as the server last confirmed them (`confirmed`, newer than the state read before it) and the change
  // still on its way (`pending`); the newest by `at` shows.
  let confirmed = null;
  let pending = null;
  let open = null;

  const idOf = (provider, model) => `${provider}/${model}`;

  function stars() {
    return [ui.state.model_picker, confirmed, pending].filter(Boolean).reduce((a, b) => (b.at > a.at ? b : a));
  }

  // The usage a model shows only while it is low: what is left, or that it is out until its limit resets, with the
  // reset time when known (SESSION-27).
  function usage(capacity) {
    if (!capacity) return null;
    if (capacity.resets_at && new Date(capacity.resets_at).getTime() <= Date.now()) return null;
    if (!["limited", "low"].includes(capacity.state)) return null;
    const out = capacity.state === "limited";
    const text = out ? "Unavailable" : capacity.remaining_percent !== null ? `${Math.round(capacity.remaining_percent)}% left` : "Nearly full";
    return { text, out, reset: capacity.resets_at ? `resets ${when(new Date(capacity.resets_at))}` : null };
  }

  // An agent's model with no name of its own ("Default") says whose default it is.
  const labelOf = (provider, model) => (model.label === "Default" ? `${providerName(provider)} default` : model.label);

  // The button in a box's line. `props` carries the box's own attributes, with a `data-key` unique on the page;
  // `capacity` is the model's when its usage should show on the button.
  function trigger(props, { provider, model, effort, capacity }, onclick) {
    const left = usage(capacity);
    const words = `${model}${effort ? `, ${EFFORT_WORDS[effort]} effort` : ""}${left ? `, ${left.text}` : ""}${left?.reset ? `, ${left.reset}` : ""}`;
    return h("button", { ...props, type: "button", class: "start-button model-trigger", "aria-haspopup": "dialog",
      "aria-label": `Model: ${words}`, title: `Model: ${words} (Ctrl+Shift+M)`, onclick },
    icon(provider), h("span", { class: "start-words" }, model, effort && h("span", { class: "model-trigger-effort", text: ` ${EFFORT_WORDS[effort]}` })),
    left && h("span", { class: "model-trigger-usage", text: left.text }), icon("chevron"));
  }

  function models(offered) {
    return Object.entries(offered)
      .flatMap(([provider, choices]) => choices.models.map((model) => ({ id: idOf(provider, model.name), provider, model, choices })))
      .sort((a, b) => (b.model.released || "").localeCompare(a.model.released || ""));
  }

  function recommended(all, favorites, capacity) {
    const now = Date.now();
    const weight = (days) => 0.5 ** (days / HALF_LIFE_DAYS);
    const picks = ui.state.model_picks;
    const coldStart = Object.keys(picks).length === 0;
    return all
      .filter((each) => !favorites.includes(each.id) && !usage(capacity(each.provider, each.model.name))?.out)
      .map((each) => {
        const released = each.model.released ? RELEASE_WEIGHT * weight((now - Date.parse(each.model.released)) / DAY_MS) : 0;
        return { each, score: released + (picks[each.id] || 0) };
      })
      .filter(({ score }) => coldStart || score >= 0.5)
      .sort((a, b) => b.score - a.score)
      .slice(0, RECOMMENDED)
      .map(({ each }) => each)
      .sort((a, b) => (b.model.released || "").localeCompare(a.model.released || ""));
  }

  // How well a model matches the search: a word that starts with it, then a word holding it, then its letters in order.
  function match(entry, query) {
    const label = labelOf(entry.provider, entry.model).toLowerCase();
    const words = `${label} ${entry.provider}`.split(/[\s().-]+/);
    if (words.some((word) => word.startsWith(query))) return 3;
    if (words.some((word) => word.includes(query))) return 2;
    if (query.length >= 3) {
      let at = 0;
      for (const letter of label) if (letter === query[at]) at += 1;
      if (at === query.length) return 1;
    }
    return 0;
  }

  function sections(state) {
    const { all, shown, tab } = state;
    const query = state.query.trim().toLowerCase();
    if (query) {
      const hits = all.map((each) => ({ each, score: match(each, query) }))
        .filter(({ score }) => score > 0)
        .map(({ each, score }) => ({ each, score: score + (shown.favorites.includes(each) ? 0.5 : 0) }));
      const floor = hits.some(({ score }) => score >= 2) ? 2 : 1;
      const kept = hits.filter(({ score }) => score >= floor).sort((a, b) => b.score - a.score).map(({ each }) => each);
      return Object.keys(state.offered).map((provider) => ({ provider, rows: kept.filter((each) => each.provider === provider) }))
        .filter(({ rows }) => rows.length > 0);
    }
    if (tab !== "top") return [{ rows: all.filter((each) => each.provider === tab) }];
    return [
      { rows: shown.favorites, empty: "Star a model to keep it here." },
      { rows: shown.recommended, divided: shown.favorites.length > 0 },
    ];
  }

  function starTip(id, retired) {
    const { favorites, default: chosen } = stars();
    if (pending?.slow && pending.id === id) return "Saving this change";
    if (retired) return "Remove from favorites";
    if (id === chosen) return "Default model for new sessions";
    return favorites.includes(id) ? "Remove from favorites; double-click to make it the default"
      : "Add to favorites; double-click to make it the default";
  }

  // A retired model's star only comes off: Cockpit stars only the models it offers.
  function starButton(state, id, retired) {
    const { favorites, default: chosen } = stars();
    const tip = starTip(id, retired);
    const starClass = ["model-star", favorites.includes(id) && "on", id === chosen && "default",
      pending?.slow && pending.id === id && "saving", state.glow === id && "saved"].filter(Boolean).join(" ");
    return h("button", { type: "button", class: starClass, "data-star": id, "aria-pressed": String(favorites.includes(id)), "aria-label": tip,
      title: tip, disabled: retired && !favorites.includes(id) }, icon("star"));
  }

  // A starred model Cockpit no longer offers (SPEC SESSION-22). It cannot be picked, so it is none of the list's options.
  function retiredRow(state, { provider, model, id }) {
    return h("div", { class: "model-row retired" }, icon(provider), h("span", { class: "model-name", text: model.label }),
      h("span", { class: "model-meta", text: "No longer offered" }), starButton(state, id, true));
  }

  function row(state, entry, index) {
    const { provider, model, id } = entry;
    const picked = state.picked.provider === provider && state.picked.model === model.name;
    const left = usage(state.capacity(provider, model.name));
    const effort = picked ? state.picked.effort : null;
    return h("div", { class: ["model-row", picked && "picked", model.efforts.length > 0 && "has-efforts", index === state.active && "active",
      index === state.expanded && "expanded"].filter(Boolean).join(" "),
      role: "option", id: `model-option-${index}`, "aria-selected": String(picked), "data-index": index },
    icon(provider),
    h("span", { class: "model-name", text: labelOf(provider, model) }),
    model.efforts.length > 0 && h("span", { class: "model-efforts" }, model.efforts.map((each) => h("button", {
      type: "button", "data-effort": each, "aria-pressed": String(each === effort), title: `${labelOf(provider, model)} at ${EFFORT_WORDS[each]} effort`,
    }, each))),
    h("span", { class: "model-meta" },
      left && h("span", { class: "model-usage", text: left.text, title: left.reset }),
      picked && icon("check")),
    !model.kept && starButton(state, id, false));
  }

  function drawList(state) {
    const parts = [];
    let index = 0;
    state.rows = [];
    const query = state.query.trim();
    const groups = sections(state);
    if (state.error) {
      parts.push(h("p", { class: "model-error", role: "alert" }, icon("alert"), h("span", { text: state.error.text }),
        h("button", { type: "button", class: "button small", "data-retry": "", text: "Try again" })));
    }
    for (const group of groups) {
      if (group.provider) parts.push(h("div", { class: "model-group", role: "presentation" }, icon(group.provider), providerName(group.provider)));
      if (group.divided && group.rows.length > 0) parts.push(h("div", { class: "model-divider", role: "separator" }));
      if (group.rows.length === 0 && group.empty) parts.push(h("p", { class: "model-empty start", text: group.empty }));
      for (const entry of group.rows) {
        if (entry.retired) { parts.push(retiredRow(state, entry)); continue; }
        state.rows.push(entry);
        parts.push(row(state, entry, index));
        index += 1;
      }
    }
    if (query && state.rows.length === 0) parts.push(h("p", { class: "model-empty", text: `No model matches “${query}”.` }));
    state.active = Math.min(state.active, Math.max(state.rows.length - 1, 0));
    // Drawing again replaces the focused star; focus stays on its new one, else on the search, so keys still reach the picker.
    const focused = state.list.contains(document.activeElement) ? document.activeElement : null;
    state.list.replaceChildren(...parts);
    if (focused) (focused.dataset.star && state.list.querySelector(`[data-star="${CSS.escape(focused.dataset.star)}"]:enabled`) || state.input).focus();
    state.input.setAttribute("aria-activedescendant", state.rows.length ? `model-option-${state.active}` : "");
    for (const tab of state.rail.children) tab.setAttribute("aria-selected", String(!query && tab.dataset.tab === state.tab));
    state.list.querySelector(".model-row.active")?.scrollIntoView({ block: "nearest" });
  }

  function close() {
    if (!open) return;
    const { dialog, trigger: from } = open;
    open = null;
    dialog.close();
    dialog.remove();
    // The box may have drawn its line again meanwhile; its new button has the same key.
    (from.isConnected ? from : document.querySelector(`[data-key="${CSS.escape(from.dataset.key)}"]`))?.focus();
  }

  function pick(state, entry, effort) {
    close();
    state.onPick({ provider: entry.provider, model: entry.model.name, effort });
  }

  // A star change shows at once and saves in the background (SPEC SESSION-22); a refusal puts back the stars Cockpit
  // has and says why, in the picker while it is open.
  function save(id, favorites, chosen) {
    const change = { favorites, default: chosen, at: Math.max(Date.now(), stars().at + 1), id, slow: false, slowAt: 0 };
    pending = change;
    if (open) open.error = null;
    redraw(null);
    const slow = setTimeout(() => {
      if (pending !== change) return;
      Object.assign(change, { slow: true, slowAt: Date.now() });
      if (open) drawList(open);
    }, SLOW_SAVE_MS);
    api("PUT", "/api/model-picker", { favorites, default: chosen, at: change.at }).then((kept) => {
      clearTimeout(slow);
      if (!confirmed || kept.at > confirmed.at) confirmed = kept;
      // A pulse that started holds at least MIN_PULSE_MS, so it never flickers, then ends in one glow.
      setTimeout(() => {
        if (pending !== change) return;
        pending = null;
        redraw(change.slow ? id : null);
      }, change.slow ? Math.max(0, change.slowAt + MIN_PULSE_MS - Date.now()) : 0);
    }, (error) => {
      clearTimeout(slow);
      if (pending !== change) return;
      pending = null;
      if (open) open.error = { text: `Stars not saved: ${error.message}`, retry: () => save(id, favorites, chosen) };
      else toast(`Stars not saved: ${error.message}`, true);
      redraw(null);
    });
  }

  // The stars changed: the open picker draws them, and every box's line the default model it now starts with.
  function redraw(glow) {
    if (open) {
      open.glow = glow;
      drawList(open);
      open.glow = null;
    }
    drawStartLines();
  }

  function toggleFavorite(state, id) {
    const { favorites, default: chosen } = stars();
    if (!favorites.includes(id)) { save(id, [...favorites, id], chosen); return; }
    const rest = favorites.filter((each) => each !== id);
    const newest = state.all.find((each) => rest.includes(each.id));
    save(id, rest, chosen === id ? newest?.id || null : chosen);
  }

  function makeDefault(id) {
    const { favorites } = stars();
    save(id, favorites.includes(id) ? favorites : [...favorites, id], id);
  }

  // Opens the picker under `trigger`. `offered` maps each agent the box may use to its choices; `picked` is the box's
  // {provider, model, effort}; `capacity(provider, model)` is a model's usage for this box; `onPick` gets the model
  // picked with its effort, null when the row itself was picked.
  function show({ trigger: from, offered, picked, capacity, onPick }) {
    close();
    const all = models(offered);
    const favorites = stars().favorites;
    // A starred model Cockpit offers nowhere any more shows after the others, so its star can come off.
    const everywhere = models(ui.state.session_options).map((each) => each.id);
    const retired = favorites.filter((id) => !everywhere.includes(id)).map((id) => {
      const [, provider, name] = id.match(/^([^/]+)\/(.+)$/);
      return { id, provider, model: { name, label: name }, retired: true };
    });
    const state = {
      trigger: from, offered, picked, capacity, onPick, all, query: "", tab: "top", active: 0, expanded: null, rows: [], glow: null, error: null,
      // The lists hold still while the picker is open, so a star does not move a row from under the pointer.
      shown: { favorites: [...all.filter((each) => favorites.includes(each.id) && everywhere.includes(each.id)), ...retired],
        recommended: recommended(all, favorites, capacity) },
    };
    const input = h("input", { type: "text", placeholder: "Search models", "aria-label": "Search models", autocomplete: "off",
      spellcheck: "false", role: "combobox", "aria-expanded": "true", "aria-controls": "model-list" });
    const tabs = ["top", ...Object.keys(offered)];
    const rail = h("div", { class: "model-rail", role: "tablist", "aria-label": "Groups" }, tabs.map((tab) => h("button", {
      type: "button", role: "tab", "data-tab": tab, title: tab === "top" ? "Favorites and recommended" : providerName(tab),
      "aria-label": tab === "top" ? "Favorites and recommended" : providerName(tab),
    }, icon(tab === "top" ? "top" : tab))));
    const list = h("div", { class: "model-list", id: "model-list", role: "listbox", "aria-label": "Models" });
    const dialog = h("dialog", { class: "model-picker", "aria-label": "Pick a model" },
      h("div", { class: "model-search" }, icon("search"), input, h("kbd", { text: "esc" })),
      h("div", { class: "model-body" }, rail, list));
    Object.assign(state, { dialog, input, rail, list });
    const start = all.findIndex((each) => each.provider === picked.provider && each.model.name === picked.model);
    const top = [...state.shown.favorites, ...state.shown.recommended].filter((each) => !each.retired);
    state.active = Math.max(top.findIndex((each) => each === all[start]), 0);
    open = state;

    input.addEventListener("input", () => { state.query = input.value; state.active = 0; state.expanded = null; drawList(state); });
    dialog.addEventListener("cancel", (event) => event.preventDefault());
    dialog.addEventListener("keydown", (event) => {
      const rows = state.rows.length;
      if (event.key === "Escape") {
        event.preventDefault(); event.stopPropagation();
        if (input.value) { input.value = ""; state.query = ""; state.active = 0; state.expanded = null; drawList(state); } else close();
      } else if ((event.key === "ArrowDown" || event.key === "ArrowUp") && rows) {
        event.preventDefault(); event.stopPropagation();
        state.active = (state.active + (event.key === "ArrowDown" ? 1 : rows - 1)) % rows;
        drawList(state);
      } else if (event.key === "Enter" && rows && !event.target.closest(".model-star, .model-efforts, .model-rail, [data-retry]")) {
        event.preventDefault(); event.stopPropagation();
        pick(state, state.rows[state.active], null);
      } else if ((event.key === "ArrowLeft" || event.key === "ArrowRight") && event.target === input && !input.value) {
        event.preventDefault(); event.stopPropagation();
        const at = tabs.indexOf(state.tab);
        state.tab = tabs[(at + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
        state.active = 0;
        state.expanded = null;
        drawList(state);
      }
    });
    // A press on the dimmed page around the picker closes it.
    dialog.addEventListener("mousedown", (event) => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) close();
    });
    // A click waits to see whether a double-click follows; clicks on two different stars each count.
    const starTimers = new Map();
    dialog.addEventListener("click", (event) => {
      if (event.target.closest("[data-retry]")) { state.error.retry(); return; }
      const star = event.target.closest("[data-star]");
      if (star) {
        const id = star.dataset.star;
        if (star.closest(".retired")) { toggleFavorite(state, id); return; }
        clearTimeout(starTimers.get(id));
        starTimers.delete(id);
        if (event.detail >= 2) makeDefault(id);
        else starTimers.set(id, setTimeout(() => { starTimers.delete(id); toggleFavorite(state, id); }, event.detail === 0 ? 0 : STAR_CLICK_MS));
        return;
      }
      const tab = event.target.closest("[data-tab]");
      if (tab) {
        state.tab = tab.dataset.tab;
        state.query = "";
        input.value = "";
        state.active = 0;
        state.expanded = null;
        drawList(state);
        input.focus();
        return;
      }
      const target = event.target.closest(".model-row[data-index]");
      if (!target) return;
      const index = Number(target.dataset.index);
      const effort = event.target.closest("[data-effort]")?.dataset.effort || null;
      // On a phone the first tap on a row shows its efforts, and the second picks it.
      if (!effort && PHONE.matches && index !== state.expanded) {
        state.active = index;
        state.expanded = index;
        drawList(state);
        return;
      }
      pick(state, state.rows[index], effort);
    });
    document.body.append(dialog);
    drawList(state);
    dialog.showModal();
    input.focus();
  }

  // Ctrl+Shift+M opens the picker of the box being typed in, else the first one on screen, and closes it again.
  // Ctrl on a Mac too: Cmd+Shift+M is the browser's own.
  document.addEventListener("keydown", (event) => {
    if (!event.ctrlKey || !event.shiftKey || event.altKey || event.metaKey || event.repeat || event.key.toLowerCase() !== "m") return;
    if (open) { event.preventDefault(); close(); return; }
    // A reply box also holds the hidden button of the new-session line its target list can switch to.
    const shown = (each) => each.offsetParent !== null;
    const box = document.activeElement?.closest?.(".composer, #add-box, .new-session-box");
    const target = [...(box || document).querySelectorAll(".model-trigger")].find(shown);
    if (!target) return;
    event.preventDefault();
    target.click();
  });

  return Object.freeze({ show, trigger, label: labelOf, defaultModel: () => stars().default });
})();
