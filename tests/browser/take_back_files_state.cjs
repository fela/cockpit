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
    ui: { composerFiles: new Map(), drafts: new Map(), expanded: new Set(), sendCount: 0, pendingRender: false, offlineCleared: false },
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
  context.putBackFiles = (name, data) => { waiting.push([name, data.unsent_images]); };
  context.document.hidden = true;
  replay({ path: "/api/steps/7/return", data: answer, words, back: "Ship it" });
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

// localStorage as the browser keeps it, over `values`.
function storage(values) {
  return {
    getItem: (name) => values.get(name) ?? null,
    setItem: (name, value) => values.set(name, String(value)),
    removeItem: (name) => values.delete(name),
    get length() { return values.size; },
    key: (index) => [...values.keys()][index] ?? null,
  };
}

// The files waiting for the board, from every name they wait under.
function waitingFiles(values) {
  return [...values].filter(([name]) => name.startsWith("cockpit.unsent-files")).flatMap(([, value]) => JSON.parse(value));
}

const errors = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/errors.js"), "utf8");
function errorsPart(from, globals) {
  const start = errors.indexOf(from);
  const end = errors.indexOf("  if (document.readyState", start);
  assert.ok(start >= 0 && end > start, `errors.js: missing boundary ${from}`);
  let ids = 0;
  const context = vm.createContext({
    PUT_BACK: "cockpit.put-back", UNSENT_FILES: "cockpit.unsent-files",
    crypto: { randomUUID: () => `id-${++ids}` }, CustomEvent: class { constructor(type, init) { Object.assign(this, { type }, init); } },
    dispatchEvent: () => true, ...globals,
  });
  vm.runInContext(`${errors.slice(start, end)}; globalThis.answered = answered;`, context);
  return context;
}

{
  // A page without the board (Settings, a page in its own tab) applies the Take back of a board page that closed:
  // the words go into storage (errors.js `putBack`) and so do the images and files, which the board takes on load.
  const values = new Map();
  const localStorage = storage(values);
  const logged = [];
  const settings = errorsPart("  function editName(entry)", {
    localStorage, navigator: { locks: webLocks() }, logError: (where, failure) => logged.push([where, failure.message]),
  });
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
    assert.equal(waitingFiles(values).length, 1, "the files wait in storage for the board");
    // A board in a hidden tab would keep them where the user does not look, so they wait for the one shown.
    await context.takeUnsentFiles();
    assert.equal(context.ui.composerFiles.get(key).length, 1, "a hidden board tab took the files");
    assert.equal(waitingFiles(values).length, 1, "a hidden board tab emptied the waiting files");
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
    assert.equal(waitingFiles(values).length, 1, "a tab hidden while it waited for the lock emptied the waiting files");
    context.navigator.locks = locks;
    context.document.hidden = false;
    // A tab whose sign-in ended has cleared its private contents, so it puts none back.
    context.ui.offlineCleared = true;
    await context.takeUnsentFiles();
    assert.equal(context.ui.composerFiles.get(key).length, 1, "a signed-out board tab took the files");
    assert.equal(waitingFiles(values).length, 1, "a signed-out board tab emptied the waiting files");
    context.ui.offlineCleared = false;
    await context.takeUnsentFiles();
    const staged = context.ui.composerFiles.get(key).map(({ kind, savedId, savedOn, name }) => ({ kind, savedId, savedOn, name }));
    assert.deepEqual(JSON.parse(JSON.stringify(staged)), [
      { kind: "image", savedId: 11, savedOn: 3 },
      { kind: "file", savedId: 21, savedOn: 3, name: "build-logs.zip" },
      { kind: "file", savedId: null, savedOn: null, name: "notes.txt" },
    ]);
    assert.equal(waitingFiles(values).length, 0, "one board tab takes them");
    await context.takeUnsentFiles();
    assert.equal(context.ui.composerFiles.get(key).length, 3);
    console.log("pass: a Take back applied by another page puts its files back above the box on the board");
  })().catch((error) => { console.error(error); process.exitCode = 1; });
}

(async () => {
  // A board tab empties the waiting files while another page puts a Take back's files back: tabs share storage but
  // not their turns, so the page's write can land between the board's read and its removal. Its files stay for the
  // next take. A page from before each write got its own name kept them all under the bare name: the board takes those too.
  const values = new Map([["cockpit.unsent-files", JSON.stringify([{ key: "msg:step:5", item_id: 2, unsent_images: [31], unsent_files: [] }])]]);
  const localStorage = storage(values);
  const navigator = { locks: webLocks() };
  const logged = [];
  const settings = errorsPart("  function editName(entry)", { localStorage, navigator, logError: (where, failure) => logged.push([where, failure.message]) });
  const sent = { ...words, targets: "cockpit.draft-targets", starts: "cockpit.draft-starts", text: "" };

  const { context } = world();
  let applied = null;
  Object.assign(context, {
    localStorage, navigator, UNSENT_FILES_KEY: "cockpit.unsent-files", safeRender() {},
    readStored(name, fallback) {
      const read = values.has(name) ? JSON.parse(values.get(name)) : fallback;
      // The other page answers its Take back just after the board read what waits.
      if (name.startsWith("cockpit.unsent-files") && !applied) applied = Promise.resolve(settings.answered({ path: "/api/steps/7/return", words: sent }, answer));
      return read;
    },
  });
  await context.takeUnsentFiles();
  await applied;
  assert.deepEqual(logged, []);
  assert.deepEqual(JSON.parse(JSON.stringify(context.ui.composerFiles.get("msg:step:5").map((one) => one.savedId))), [31]);
  const left = waitingFiles(values);
  assert.deepEqual(JSON.parse(JSON.stringify(left.map((one) => [one.key, one.unsent_images]))), [[key, [11]]],
    "the files put back while a board tab took the waiting ones were lost");
  await context.takeUnsentFiles();
  assert.deepEqual(JSON.parse(JSON.stringify(context.ui.composerFiles.get(key).map((one) => one.savedId))), [11, 21]);
  console.log("pass: files put back while a board tab takes the waiting ones stay for the next take");
})().catch((error) => { console.error(error); process.exitCode = 1; });

(async () => {
  // The page replaying a Take back closes the moment it forgets the saved action, here while a board tab holds the
  // files' lock: the action, to send again, or the files it gave back must be in storage then (errors.js `sendOne`).
  const values = new Map();
  const localStorage = storage(values);
  const logged = [];
  const kept = new Set(["a1"]);
  let atForget = null;
  const entry = {
    user: "u", until: 9, at: 0, path: "/api/steps/7/return", method: "POST", body: "{}",
    words: { ...words, targets: "cockpit.draft-targets", starts: "cockpit.draft-starts", text: "" },
  };
  const page = errorsPart("  async function sendOne(", {
    localStorage, stored: new Set(), scope: "u", scopeUntil: 9, revoked: false, KEEP_MS: Infinity, Date: { now: () => 1 },
    navigator: { locks: { request: () => new Promise(() => {}) } },
    queuedAction: () => true, withJson: null,
    throughRestart: async () => ({ response: { ok: true, status: 200 }, data: answer }),
    forget(action) { kept.delete(action); atForget = waitingFiles(values).map((one) => one.unsent_images); },
    logError: (where, failure) => logged.push([where, failure.message]),
  });
  vm.runInContext("globalThis.sendOne = sendOne;", page);
  const next = await Promise.race([page.sendOne("a1", entry), new Promise((resolve) => setTimeout(() => resolve("waiting"), 50))]);
  assert.deepEqual(logged, []);
  assert.deepEqual(kept, new Set(), "the replay kept the action it sent");
  assert.deepEqual(JSON.parse(JSON.stringify(atForget)), [[11]], "a page closed as the replay forgot its Take back lost the files");
  assert.equal(next, true, "the replay waited on the board tab's lock");
  assert.deepEqual(JSON.parse(values.get("cockpit.drafts")), [[key, "Ship it"]]);
  console.log("pass: a Take back replay stores its files before it forgets the action");
})().catch((error) => { console.error(error); process.exitCode = 1; });
