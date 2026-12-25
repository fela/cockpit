// The page-choice bridge coalesces typing, guards pending text, and flushes before an answer.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const source = (name) => fs.readFileSync(path.join(folder, name), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));
const noop = () => {};
function world(top) {
  const handlers = new Map(), timers = new Map(), sent = [], held = new Set(), notes = [], shown = [], errors = [], reads = [];
  let timerId = 0;
  let show;
  const frame = { contentWindow: { postMessage: (data) => shown.push({ ...data.cockpitChoices.choices }) }, getAttribute: () => "/pages/3/figure", dataset: { step: "7" } };
  const context = vm.createContext({ CustomEvent, TRY_MS: 30000,
    document: { querySelectorAll: () => [frame], addEventListener: (_name, fn) => { show = fn; } }, logError: (_where, error) => errors.push(error),
    readThroughRestart: () => new Promise((resolve) => reads.push((chosen) => resolve({ data: { choices: [{ name: "field", chosen }] } }))),
    setTimeout: (fn) => { const id = ++timerId; timers.set(id, fn); return id; },
    clearTimeout: (id) => timers.delete(id),
    addEventListener: (name, fn) => handlers.set(name, fn),
    dispatchEvent: (event) => notes.push(event.detail),
    holdLeave: (work) => { held.add(work); work.finally(() => held.delete(work)); },
    replyData: ({ data }) => data,
    sendAction: async (_url, options) => {
      sent.push(JSON.parse(options.body));
      return { data: {} };
    },
  });
  context.window = context;
  if (top) context.top = top;
  vm.runInContext(source("page-choices.js"), context);
  const message = (body) => handlers.get("message")({ source: frame.contentWindow, data: { cockpitChoices: body } });
  const choose = (chosen, typing) => message({ type: "chose", name: "field", chosen, label: "", typing });
  const settle = () => context.CockpitChoices.settled(7);
  return { context, message, choose, sent, held, timers, notes, settle, shown, errors, reads, show: () => show() };
}
(async () => {
  {
    const w = world();
    for (let i = 1; i <= 91; ++i) {
      w.choose("x".repeat(i), true);
      await tick(); // A fast server could finish each save before the next keystroke.
    }
    assert.equal(w.sent.length, 0, "typing writes before the quiet interval");
    assert.equal(w.held.size, 1, "waiting text must guard leaving");
    assert.equal(w.timers.size, 1, "keystrokes accumulate timers");
    await w.settle();
    assert.equal(w.sent.length, 1);
    assert.equal(w.sent[0].chosen, "x".repeat(91));
    assert.equal(w.held.size, 0);
    assert.equal(w.timers.size, 0);
    console.log("PASS 91 typing events: 1 PUT; Send flushes the final text and clears the leave guard");
  }
  {
    const w = world();
    w.choose("paused", true);
    for (const fn of [...w.timers.values()]) fn();
    await tick();
    assert.equal(w.sent[0].chosen, "paused", "a typing pause must save without Send");
    w.choose("blurred", true);
    w.message({ type: "flush", name: "field" });
    await tick();
    assert.equal(w.sent.at(-1).chosen, "blurred");
    w.choose(["yes"], false);
    assert.deepEqual(w.sent.at(-1).chosen, ["yes"], "checkbox changes must save immediately");
    await w.settle();
    console.log("PASS typing pauses, blur, and immediate checkbox saves");
  }
  {
    const w = world();
    let finish;
    const gate = new Promise((resolve) => { finish = resolve; });
    w.context.sendAction = async (_url, options) => {
      w.sent.push(JSON.parse(options.body));
      if (w.sent.length === 1) await gate;
      return { data: {} };
    };
    w.choose("first", false);
    w.choose("middle", true);
    w.choose("last", true);
    const answer = w.settle();
    await tick();
    assert.equal(w.sent.length, 1);
    finish();
    await tick();
    assert.equal(w.timers.size, 0, "Send must flush text waiting behind an in-flight save");
    await answer;
    assert.deepEqual(w.sent.map((body) => body.chosen), ["first", "last"]);
    assert.equal(w.held.size, 0);
    console.log("PASS slow saves retain the newest queued text and hold the answer");
  }
  {
    // Each save waits for its own `answer`.
    const slow = (top) => {
      const w = world(top), answers = [];
      w.context.sendAction = (_url, options) => {
        w.sent.push(JSON.parse(options.body));
        return new Promise((resolve, reject) => answers.push({ works: () => resolve({ data: {} }), fails: () => reject(new Error("offline")) }));
      };
      return { ...w, answers };
    };

    const during = slow();
    during.show();
    during.choose("b", false);
    await tick();
    during.reads.shift()("a");
    await tick();
    assert.deepEqual(during.shown, [{ field: "b" }], "a read from before the choice puts the old one back while the new one saves");
    during.show();
    during.answers.shift().works();
    await tick();
    during.reads.shift()("a");
    await tick();
    assert.equal(during.shown.length, 1, "a read that a save overtook reaches the page");
    during.reads.shift()("b");
    await tick();
    assert.deepEqual(during.shown.at(-1), { field: "b" });
    during.show();
    during.reads.shift()("c");
    await tick();
    assert.deepEqual(during.shown.at(-1), { field: "c" }, "a saved choice hides a later one from another device");

    const loaded = slow();
    loaded.choose(null, false);
    await tick();
    loaded.message({ type: "ready" });
    loaded.reads.shift()("a");
    await tick();
    assert.deepEqual(loaded.shown, [{ field: null }], "a page that loads while a cleared choice saves shows the old choice");
    loaded.answers.shift().fails();
    await tick();
    loaded.message({ type: "ready" });
    loaded.reads.shift()("a");
    await tick();
    assert.deepEqual(loaded.shown.at(-1), { field: null }, "a page hides the choice that failed to save and goes with the next Send");

    loaded.message({ type: "chose", name: "other", chosen: "x", label: "", typing: false });
    const sends = [loaded.settle(), loaded.settle()];
    while (loaded.answers.length) {
      loaded.answers.shift().works();
      await tick();
    }
    await Promise.all(sends);
    assert.equal(loaded.held.size, 0, "two Sends that wait for one save, then both retry a failed choice, leave it unfinished");

    const twice = slow();
    twice.message({ type: "ready" });
    twice.message({ type: "ready" });
    const [first, second] = twice.reads.splice(0);
    second("b");
    await tick();
    first("a");
    await tick();
    assert.deepEqual(twice.shown, [{ field: "b" }], "a read overtaken by a newer one puts the older choice back");

    const old = slow({ CockpitChoices: { save: noop, flush: noop, settled: async () => {} } });
    old.show();
    old.reads.shift()("a");
    await tick();
    assert.deepEqual(old.shown, [{ field: "a" }], "a page in a tab from before an update misses the saved choices");
    assert.deepEqual(old.errors, []);
    console.log("PASS a page shows the newest choice through slow reads and saves, also in a tab from before an update");
  }
  {
    const pending = [], errors = [];
    let reads = 0, rendered = 0;
    const context = vm.createContext({
      api: () => { ++reads; return new Promise((resolve, reject) => pending.push({resolve, reject})); },
      logError: (_where, error) => errors.push(error), renderPreview: () => { ++rendered; },
    });
    const pages = source("pages.js");
    vm.runInContext('let state;\n' + pages.slice(pages.indexOf("let stateLoad ="), pages.indexOf("function refresh()", pages.indexOf("let stateLoad ="))), context);
    const first = vm.runInContext("loadState()", context);
    for (let i = 0; i < 91; ++i) vm.runInContext("loadState()", context);
    assert.equal(reads, 1, "choice saves overlap full status reads");
    pending.shift().resolve({revision: 1});
    await tick();
    assert.equal(reads, 2, "saves during a read need one fresh status after it");
    await first;
    pending.shift().resolve({revision: 2});
    await tick();
    assert.equal(vm.runInContext("state.revision", context), 2);
    const slow = vm.runInContext("loadState().then(renderPreview)", context);
    const before = rendered;
    for (let i = 0; i < 5; ++i) {
      vm.runInContext("loadState()", context);
      pending.shift().resolve({revision: 10 + i});
      await tick();
      assert.ok(rendered > before + i, "continuing refreshes starve redraws");
      assert.equal(pending.length, 1, "refreshes overlap pending status reads");
    }
    pending.shift().resolve({revision: 20});
    await slow;
    await tick();
    const failed = vm.runInContext("loadState()", context);
    pending.shift().reject(new Error("status unavailable"));
    await failed;
    assert.equal(errors.length, 1);
    const recovered = vm.runInContext("loadState()", context);
    pending.shift().resolve({revision: 3});
    await recovered;
    assert.equal(vm.runInContext("state.revision", context), 3);
    console.log("PASS 91 saves during a slow status read share one subsequent read; failures recover");
  }
  {
    const posts = [], handlers = new Map();
    const field = { name: "comment", localName: "textarea", value: "First", labels: [] };
    const parent = { postMessage: (data) => posts.push(data.cockpitChoices) };
    const context = vm.createContext({ parent, CustomEvent,
      document: { readyState: "complete", querySelectorAll: () => [field],
        addEventListener: (name, fn) => handlers.set(name, fn) },
      addEventListener: noop, dispatchEvent: noop,
    });
    context.window = context;
    vm.runInContext(source("page-choices-frame.js"), context);
    handlers.get("input")({ target: field, type: "input" });
    handlers.get("change")({ target: field, type: "change" });
    assert.equal(posts.filter((entry) => entry.type === "chose").length, 1, "blur resends the same text");
    assert.equal(posts.at(-1).type, "flush");
    field.value = "";
    handlers.get("input")({ target: field, type: "input" });
    assert.equal(posts.at(-1).chosen, null, "clearing text must still save");
    console.log("PASS the frame reports text once, flushes on blur, and preserves clearing");
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
