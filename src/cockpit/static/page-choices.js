"use strict";

// Choices on shared pages (SPEC NEXT-48), on Cockpit's side: every framed page (`/pages/N/figure`) tells this page
// when it loads and when the user chooses in it (page-choices-frame.js). This sends the frame the choices saved
// before and saves each new one, with the step the frame shows the page for (its `data-step`), so the choice goes
// with the user's next answer to that step. A step that no longer takes it gets the choice saved on the page alone.
//
// The page's own scripts can post the same messages, so a message counts only from a frame of a page, and only in
// the shape below; the worst a forged one does is save a choice on its own page.
(() => {
  const NAME_MAX = 200;
  const VALUE_MAX = 2000;
  const VALUES_MAX = 100;
  // The longest label the server takes (app.py PageChoiceSet); it keeps the first 2000 characters.
  const LABEL_MAX = 4000;

  const frameOf = (source) => [...document.querySelectorAll("iframe")].find((frame) => frame.contentWindow === source) || null;
  const pageOf = (frame) => Number(/\/pages\/(\d+)\/figure/.exec(frame.getAttribute("src") || "")?.[1]) || null;
  const stepOf = (frame) => Number(frame.dataset.step) || null;
  // The server counts characters, where `length` counts an emoji as two.
  const within = (text, max) => text.length <= max || [...text].length <= max;
  const isValue = (value) => typeof value === "string" && within(value, VALUE_MAX);

  // A choice the server would refuse (store.set_page_choice), refused here in its words and with its status, so its
  // save fails as one the server refused: the user sees it was not saved, and the step's answer waits for it.
  function refusal(chosen) {
    const values = chosen === null ? [] : Array.isArray(chosen) ? chosen : [chosen];
    if (!values.every((value) => typeof value === "string")) {
      return Object.assign(new Error("a choice is text, a list of texts or empty"), { status: 400 });
    }
    if (values.length > VALUES_MAX || !values.every(isValue)) {
      return Object.assign(new Error(`a choice holds at most ${VALUES_MAX} values of ${VALUE_MAX} characters`), { status: 400 });
    }
    return null;
  }

  async function put(pageId, body) {
    return replyData(await sendAction(`/api/item-pages/${pageId}/choices`, {
      method: "PUT", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
    }, TRY_MS, null));
  }

  // Tells the page the choice was saved: the `cockpit:choice` event, which the pages showing a step listen to.
  const saved = (detail) => dispatchEvent(new CustomEvent("cockpit:choice", { detail }));

  // Saves go through the topmost Cockpit window, the main page when the Pages view is its layer (page-overlay.js),
  // so a save outlives a layer closed while it runs and one queue orders the saves of every view. For one page and
  // name they go one at a time, so the last choice is the one saved: a choice made while one saves waits, and a
  // newer one replaces it while it waits. `settled(stepId)` resolves once every save is done, tries once more each
  // choice made for that step whose last save failed, and fails while one still fails; an answer to the step waits
  // for it, so it carries the choices just made, or does not go. A failed save for another step holds up no other
  // answer, and a choice on a page since removed holds up none, as it has nowhere to go.
  const queue = (() => {
    try {
      if (window.top !== window && window.top.CockpitChoices) return window.top.CockpitChoices;
    } catch {
      // Not framed by Cockpit: this window keeps its own queue.
    }
    const waiting = new Map();
    const running = new Set();
    const delays = new Map();
    // Per page and name, the save that failed last, to try again, and why; a later save that works clears it.
    const failed = new Map();
    // Per page and name, the newest choice until its save works: it waits, saves or failed.
    const unsaved = new Map();
    let ended = 0;
    return {
      save,
      // By name, what the user chose on the page that is not saved yet.
      unsaved: (pageId) => Object.fromEntries([...unsaved.values()].filter((each) => each.pageId === pageId).map(({ body }) => [body.name, body.chosen])),
      // How many saves have ended so far.
      ended: () => ended,
      flush(pageId, name) {
        const key = `${pageId} ${name}`;
        const next = waiting.get(key);
        if (next) next.typing = false;
        delays.get(key)?.();
      },
      async settled(stepId) {
        for (const next of waiting.values()) if (next) next.typing = false;
        for (const flush of delays.values()) flush();
        while (running.size) await Promise.all(running);
        for (const failure of failed.values()) if (failure.body.step_id === stepId) save(failure.pageId, failure.body, failure.done, false);
        while (running.size) await Promise.all(running);
        const failure = [...failed.values()].find((entry) => entry.body.step_id === stepId);
        if (failure) throw new Error(`A choice on a page was not saved (${failure.error}); choose it again, then send`);
      },
    };
    function save(pageId, body, done, typing) {
      const key = `${pageId} ${body.name}`;
      dispatchEvent(new CustomEvent("cockpit:choice-made", { detail: { pageId } }));
      unsaved.set(key, { pageId, body });
      const queued = waiting.has(key);
      waiting.set(key, { body, done, typing });
      // A blur or explicit choice flushes the text that was waiting. More typing restarts its quiet interval.
      if (delays.has(key)) delays.get(key)(typing);
      if (queued) return;
      const work = (async () => {
        while (waiting.get(key)) {
          if (waiting.get(key).typing) await new Promise((resolve) => {
            let timer;
            const finish = () => { clearTimeout(timer); delays.delete(key); resolve(); };
            const delay = (again) => {
              clearTimeout(timer);
              if (again) timer = setTimeout(finish, 500);
              else finish();
            };
            delays.set(key, delay);
            delay(true);
          });
          const next = waiting.get(key);
          waiting.set(key, null);
          const error = await saveOne(pageId, next.body, next.done);
          if (error) failed.set(key, { pageId, ...next, error });
          else {
            failed.delete(key);
            if (unsaved.get(key)?.body === next.body) unsaved.delete(key);
          }
          ended++;
        }
        waiting.delete(key);
      })();
      running.add(work);
      // Later keystrokes wait only in memory until the earlier save finishes; keep leaving guarded through the loop.
      holdLeave(work);
      work.finally(() => running.delete(work));
    }
  })();
  window.CockpitChoices = queue;

  function choose(frame, pageId, message) {
    if (typeof message.name !== "string" || !message.name || !within(message.name, NAME_MAX)) return;
    // A page loading ahead, hidden (pages.js): its choice waits until the user opens the page.
    if (window.cockpitHold) {
      window.cockpitHold.push(() => choose(frame, pageId, message));
      return;
    }
    const text = typeof message.label === "string" ? message.label : "";
    const label = within(text, LABEL_MAX) ? text : [...text].slice(0, LABEL_MAX).join("");
    const body = { name: message.name, chosen: message.chosen, label, step_id: stepOf(frame) };
    queue.save(pageId, body, saved, message.typing === true);
  }

  // `done` tells the view the choice came from; that view may be gone by then. Returns why the save failed, or null
  // when it was saved or its page is gone.
  async function saveOne(pageId, body, done) {
    const tell = (detail) => {
      try {
        done(detail);
      } catch {
        // The layer that showed the page closed meanwhile.
      }
      // And this window, whose steps list the choices that go with their answers.
      dispatchEvent(new CustomEvent("cockpit:choice-saved", { detail }));
    };
    try {
      const refused = refusal(body.chosen);
      if (refused) throw refused;
      await put(pageId, body);
      tell({ pageId, stepId: body.step_id, name: body.name, ok: true });
      return null;
    } catch (error) {
      // The step went to its session or closed while the page was open: the choice stays on the page.
      if (error.status === 409 && body.step_id !== null) {
        try {
          await put(pageId, { ...body, step_id: null });
          tell({ pageId, stepId: null, name: body.name, ok: true });
          return null;
        } catch (again) {
          error = again;
        }
      }
      logError("saving a choice on a page", error);
      tell({ pageId, stepId: body.step_id, name: body.name, ok: false, error: error.message });
      return error.status === 404 ? null : error.message;
    }
  }

  // Sends the frame the saved choices, with those not saved yet over them. A save that ends during the read may be
  // missing in it, so the read starts again. The main page of a tab opened before an update of Cockpit may hold a queue
  // that lacks `unsaved` and `ended`; the frame then gets the saved choices alone.
  // Two reads for one frame can come back out of order: an answer older than the one the frame shows is dropped.
  let reads = 0;
  const shows = new WeakMap();
  async function restore(frame, pageId) {
    try {
      let data;
      let turn;
      let ended;
      do {
        turn = ++reads;
        ended = queue.ended?.();
        data = replyData(await readThroughRestart(`/api/item-pages/${pageId}/choices`, { credentials: "same-origin" }));
      } while (queue.ended?.() !== ended);
      if (shows.get(frame) > turn) return;
      shows.set(frame, turn);
      const choices = { ...Object.fromEntries(data.choices.map((choice) => [choice.name, choice.chosen])), ...queue.unsaved?.(pageId) };
      frame.contentWindow?.postMessage({ cockpitChoices: { type: "set", choices } }, "*");
    } catch (error) {
      logError("reading a page's choices", error);
    }
  }

  addEventListener("message", (event) => {
    const message = event.data && event.data.cockpitChoices;
    if (!message || typeof message !== "object") return;
    const frame = frameOf(event.source);
    const pageId = frame && pageOf(frame);
    if (!pageId) return;
    if (message.type === "ready") restore(frame, pageId);
    else if (message.type === "chose") choose(frame, pageId, message);
    else if (message.type === "flush" && typeof message.name === "string") queue.flush(pageId, message.name);
  });

  // A page that waited hidden (pages.js) shows the choices made meanwhile, on another device say.
  document.addEventListener("cockpit:shown", () => {
    for (const frame of document.querySelectorAll("#pages-preview iframe")) {
      const pageId = pageOf(frame);
      if (pageId) restore(frame, pageId);
    }
  });

})();
