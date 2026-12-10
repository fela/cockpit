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
