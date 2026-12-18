// A Take back left behind by a closed page and replayed after a reload (errors.js `answered`) puts the stopped
// message's images and files back above the step's reply box, as the page that sent it does (`tookBack`, SPEC MSG-18).
// Runs app.js's own functions with small substitutes; needs no browser or server.
// Usage, from the checkout: node tests/browser/take_back_files_state.cjs
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
function part(from, to) {
  const start = app.indexOf(from);
  const end = app.indexOf(to, start + from.length);
  assert.ok(start >= 0 && end > start, `app.js: missing boundary ${from}`);
  return app.slice(start, end);
}

function world() {
  const handlers = new Map();
  const toasts = [];
  const context = vm.createContext({
    ui: { composerFiles: new Map(), drafts: new Map(), expanded: new Set(), sendCount: 0, pendingRender: false },
    DRAFTS_KEY: "cockpit.drafts", NOT_PUT_BACK: "Your words were not put back.",
    restoreTarget: () => true,
    restoreDraft: (key, words) => context.ui.drafts.set(key, words),
    drawStaged() {},
    toast: (text) => toasts.push(text),
    addEventListener: (name, handler) => handlers.set(name, handler),
    document: { hidden: false },
  });
  context.window = context;
  vm.runInContext(part("function stagedFiles(key)", "// Uploads the files not yet on this item"), context);
  vm.runInContext(part("function restoreUnsentFiles(", "// Reopen, unsnooze and return only undo"), context);
  vm.runInContext(part('window.addEventListener("cockpit:left-answered"', "// Another tab changed the stored drafts"), context);
  const replay = (detail) => handlers.get("cockpit:left-answered")({ detail, preventDefault() {} });
  return { context, replay, toasts };
}

const key = "msg:step:7";
const words = { store: "cockpit.drafts", key, text: "Ship it" };
const answer = {
  id: 7, item_id: 3, stopped: true, unsent: "Ship it",
  unsent_images: [11], unsent_files: [{ id: 21, name: "build-logs.zip", size: 3145728 }],
};

{
  const { context, replay, toasts } = world();
  // A file staged since the reload stays, after the ones put back.
  context.ui.composerFiles.set(key, [{ id: "file-0", kind: "file", name: "notes.txt", size: 10, file: {}, savedId: null, savedOn: null }]);
  replay({ path: "/api/steps/7/return", data: answer, words, back: "Ship it" });
  const staged = context.ui.composerFiles.get(key).map(({ kind, savedId, savedOn, url, name }) => ({ kind, savedId, savedOn, url, name }));
  assert.deepEqual(JSON.parse(JSON.stringify(staged)), [
    { kind: "image", savedId: 11, savedOn: 3, url: "/item-images/11" },
    { kind: "file", savedId: 21, savedOn: 3, name: "build-logs.zip" },
    { kind: "file", savedId: null, savedOn: null, name: "notes.txt" },
  ]);
  assert.equal(context.ui.drafts.get(key), "Ship it");
  assert.match(toasts.at(-1), /Your words are back/);
  // The same answer replayed twice (a second tab) puts each back once.
  replay({ path: "/api/steps/7/return", data: answer, words, back: "Ship it" });
  assert.equal(context.ui.composerFiles.get(key).length, 3);
  console.log("pass: a Take back replayed after a reload puts its images and files back above the box");
}

{
  // Another press left behind that keeps its words carries no `unsent_images`: nothing is staged.
  const { context, replay } = world();
  replay({ path: "/api/steps/7/snooze", data: { id: 7, item_id: 3 }, words: { ...words, back: true }, back: "Ship it" });
  assert.equal(context.ui.composerFiles.has(key), false);
  console.log("pass: a press that is not a Take back stages nothing");
}

{
  // A box that writes to another session since keeps what it holds.
  const { context, replay } = world();
  context.restoreTarget = () => false;
  replay({ path: "/api/steps/7/return", data: answer, words, back: "Ship it" });
  assert.equal(context.ui.composerFiles.has(key), false);
  console.log("pass: a box that writes elsewhere gets no files back");
}

{
  // A board in a hidden tab would keep the files where the user does not look: they wait in storage for the board
  // tab shown (errors.js `putBackFiles`), while the words go back into the shared drafts as before.
  const { context, replay } = world();
  const waiting = [];
  const write = Promise.resolve();
  context.putBackFiles = (name, data) => { waiting.push([name, data.unsent_images]); return write; };
  context.document.hidden = true;
  const detail = { path: "/api/steps/7/return", data: answer, words, back: "Ship it" };
  replay(detail);
  assert.equal(detail.writing, write, "the replay cannot wait for the hidden tab's write");
  assert.equal(context.ui.composerFiles.has(key), false, "a hidden board tab staged the files");
  assert.deepEqual(JSON.parse(JSON.stringify(waiting)), [[key, [11]]]);
  assert.equal(context.ui.drafts.get(key), "Ship it");
  console.log("pass: a hidden board tab leaves a replayed Take back's files in storage for the tab shown");
}

// Web Locks as the browser grants them: one holder of a name at a time, the others in the order they asked.
function webLocks() {
  const tails = new Map();
  return {
    request(name, ...rest) {
      const callback = rest.at(-1);
      const run = (tails.get(name) || Promise.resolve()).then(() => callback({ name }));
      tails.set(name, run.catch(() => {}));
      return run;
    },
  };
}

{
  // A page without the board (Settings, a page in its own tab) applies the Take back of a board page that closed:
  // the words go into storage (errors.js `putBack`) and so do the images and files, which the board takes on load.
  const errors = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/errors.js"), "utf8");
  const from = errors.indexOf("  function editName(entry)");
  const to = errors.indexOf("  if (document.readyState", from);
  assert.ok(from >= 0 && to > from, "errors.js: missing boundary");
  const values = new Map();
  const localStorage = {
    getItem: (name) => values.get(name) ?? null,
    setItem: (name, value) => values.set(name, String(value)),
    removeItem: (name) => values.delete(name),
  };
  const logged = [];
  const settings = vm.createContext({
    localStorage, navigator: { locks: webLocks() }, PUT_BACK: "cockpit.put-back", UNSENT_FILES: "cockpit.unsent-files",
    crypto: { randomUUID: () => "id" }, CustomEvent: class { constructor(type, init) { Object.assign(this, { type }, init); } },
    dispatchEvent: () => true, logError: (where, failure) => logged.push([where, failure.message]),
  });
  vm.runInContext(`${errors.slice(from, to)}; globalThis.answered = answered;`, settings);
  const sent = { ...words, targets: "cockpit.draft-targets", starts: "cockpit.draft-starts", text: "" };
  const applying = settings.answered({ path: "/api/steps/7/return", words: sent }, answer);
  assert.deepEqual(JSON.parse(values.get("cockpit.drafts")), [[key, "Ship it"]]);

  const { context } = world();
  Object.assign(context, {
    localStorage, UNSENT_FILES_KEY: "cockpit.unsent-files",
    navigator: { locks: { request: async (name, callback) => callback({ name }) } },
    readStored: (name, fallback) => (values.has(name) ? JSON.parse(values.get(name)) : fallback),
    safeRender() {},
    document: { hidden: true },
  });
  context.ui.composerFiles.set(key, [{ id: "file-0", kind: "file", name: "notes.txt", size: 10, file: {}, savedId: null, savedOn: null }]);
  (async () => {
    await applying;
    assert.deepEqual(logged, []);
    assert.ok(values.has("cockpit.unsent-files"), "the files wait in storage for the board");
    // A board in a hidden tab would keep them where the user does not look, so they wait for the one shown.
    await context.takeUnsentFiles();
    assert.equal(context.ui.composerFiles.get(key).length, 1, "a hidden board tab took the files");
    assert.ok(values.has("cockpit.unsent-files"), "a hidden board tab emptied the waiting files");
    // The user can leave the tab while it waits for the lock.
    const locks = context.navigator.locks;
    let grant;
    context.navigator.locks = { request: async (name, callback) => { await new Promise((resolve) => { grant = resolve; }); return callback({ name }); } };
    context.document.hidden = false;
    const waited = context.takeUnsentFiles();
    context.document.hidden = true;
    grant();
    await waited;
    assert.equal(context.ui.composerFiles.get(key).length, 1, "a tab hidden while it waited for the lock took the files");
    assert.ok(values.has("cockpit.unsent-files"), "a tab hidden while it waited for the lock emptied the waiting files");
    context.navigator.locks = locks;
    context.document.hidden = false;
    await context.takeUnsentFiles();
    const staged = context.ui.composerFiles.get(key).map(({ kind, savedId, savedOn, name }) => ({ kind, savedId, savedOn, name }));
    assert.deepEqual(JSON.parse(JSON.stringify(staged)), [
      { kind: "image", savedId: 11, savedOn: 3 },
      { kind: "file", savedId: 21, savedOn: 3, name: "build-logs.zip" },
      { kind: "file", savedId: null, savedOn: null, name: "notes.txt" },
    ]);
    assert.equal(values.has("cockpit.unsent-files"), false, "one board tab takes them");
    await context.takeUnsentFiles();
    assert.equal(context.ui.composerFiles.get(key).length, 3);
    console.log("pass: a Take back applied by another page puts its files back above the box on the board");
  })().catch((error) => { console.error(error); process.exitCode = 1; });
}

(async () => {
  // A board tab empties the waiting files while another page puts a Take back's files back: tabs share storage but
  // not their turns, so the page's write can land between the board's read and its removal. Under one lock it waits
  // for the board's take, and its files stay for the next one.
  const errors = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/errors.js"), "utf8");
  const from = errors.indexOf("  function editName(entry)");
  const to = errors.indexOf("  if (document.readyState", from);
  const values = new Map([["cockpit.unsent-files", JSON.stringify([{ key: "msg:step:5", item_id: 2, unsent_images: [31], unsent_files: [] }])]]);
  const localStorage = {
    getItem: (name) => values.get(name) ?? null,
    setItem: (name, value) => values.set(name, String(value)),
    removeItem: (name) => values.delete(name),
  };
  const navigator = { locks: webLocks() };
  const logged = [];
  const settings = vm.createContext({
    localStorage, navigator, PUT_BACK: "cockpit.put-back", UNSENT_FILES: "cockpit.unsent-files",
    crypto: { randomUUID: () => "id" }, CustomEvent: class { constructor(type, init) { Object.assign(this, { type }, init); } },
    dispatchEvent: () => true, logError: (where, failure) => logged.push([where, failure.message]),
  });
  vm.runInContext(`${errors.slice(from, to)}; globalThis.answered = answered;`, settings);
  const sent = { ...words, targets: "cockpit.draft-targets", starts: "cockpit.draft-starts", text: "" };

  const { context } = world();
  let applied = null;
  Object.assign(context, {
    localStorage, navigator, UNSENT_FILES_KEY: "cockpit.unsent-files", safeRender() {},
    readStored(name, fallback) {
      const read = values.has(name) ? JSON.parse(values.get(name)) : fallback;
      // The other page answers its Take back just after the board read what waits.
      if (name === "cockpit.unsent-files" && !applied) applied = Promise.resolve(settings.answered({ path: "/api/steps/7/return", words: sent }, answer));
      return read;
    },
  });
  await context.takeUnsentFiles();
  await applied;
  assert.deepEqual(logged, []);
  assert.deepEqual(JSON.parse(JSON.stringify(context.ui.composerFiles.get("msg:step:5").map((one) => one.savedId))), [31]);
  const left = JSON.parse(values.get("cockpit.unsent-files") || "[]");
  assert.deepEqual(JSON.parse(JSON.stringify(left.map((one) => [one.key, one.unsent_images]))), [[key, [11]]],
    "the files put back while a board tab took the waiting ones were lost");
  await context.takeUnsentFiles();
  assert.deepEqual(JSON.parse(JSON.stringify(context.ui.composerFiles.get(key).map((one) => one.savedId))), [11, 21]);
  console.log("pass: files put back while a board tab takes the waiting ones stay for the next take");
})().catch((error) => { console.error(error); process.exitCode = 1; });
