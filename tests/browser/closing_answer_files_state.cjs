// A closing answer, which stands in for Task done while the reply box has no words (SPEC CONTROL-31), keeps the task
// open when files wait above the box, as Task done does: files go only with words (SPEC MSG-18).
// Runs app.js's own functions with small substitutes; needs no browser or server.
// Usage, from the checkout: node tests/browser/closing_answer_files_state.cjs
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
const from = app.indexOf("// Task done on an item's last open step");
const to = app.indexOf("// A move Cockpit recommends", from);
assert.ok(from >= 0 && to > from, "app.js: missing boundary");

function world(target) {
  const toasts = [];
  const finishes = [];
  const key = "msg:step:7";
  const context = vm.createContext({
    ui: {
      drafts: new Map(), busy: new Set(),
      composerFiles: new Map([[key, [{ id: "file-0", kind: "file", name: "crash.log", size: 10, file: {}, savedId: null, savedOn: null }]]]),
    },
    stagedFiles: (name) => context.ui.composerFiles.get(name) || [],
    toast: (text) => toasts.push(text),
    finishItem: (...args) => { finishes.push(args); return Promise.resolve(true); },
    h: (tag, props, ...children) => ({ tag, props, children }),
    icon: () => null, sessionBot: () => null,
    drawsTaskDone: true,
  });
  vm.runInContext(app.slice(from, to), context);
  const step = { id: 7, item_id: 3, target, answers: [{ text: "All good, close it", closes: true, action: null }] };
  const [split] = context.answerButtons(step, "the session", null).children[0];
  const [closer] = split.children;
  const card = { querySelector: (selector) => (selector === ".task-done" && context.drawsTaskDone ? {} : null) };
  const pressed = { closest: (selector) => (selector === ".answers" ? card : pressed) };
  return { context, key, toasts, finishes, press: () => closer.props.onclick({ currentTarget: pressed }) };
}

(async () => {
  {
    const { context, key, toasts, finishes, press } = world({ session_id: "s1" });
    assert.equal(await press(), false);
    assert.deepEqual(finishes, [], "the task stays open");
    assert.equal(context.ui.composerFiles.get(key).length, 1, "the file stays above the box");
    assert.equal(toasts.at(-1), "Not done: add words to send the file, or remove it");
    console.log("pass: a closing answer with a file waiting and no words keeps the task and the file");
  }
  {
    const { toasts, finishes, press } = world(null);
    assert.equal(await press(), false);
    assert.deepEqual(finishes, []);
    assert.equal(toasts.at(-1), "Not done: no session takes the file. Remove it");
    console.log("pass: on a step with no session the notice says to remove the file");
  }
  {
    const { context, key, toasts, finishes, press } = world({ session_id: "s1" });
    context.ui.drafts.set(key, "Here is the log");
    assert.equal(await press(), false);
    assert.deepEqual(finishes, [], "the task stays open");
    assert.equal(context.ui.drafts.get(key), "Here is the log", "the words stay in the box");
    assert.equal(context.ui.composerFiles.get(key).length, 1, "the file stays above the box");
    assert.equal(toasts.at(-1), "Not done: use Task done + send, or clear the box");
    console.log("pass: a closing answer with words typed keeps the task, the words and the file");
  }
  {
    const { context, key, toasts, finishes, press } = world({ session_id: "s1" });
    context.drawsTaskDone = false;
    context.ui.drafts.set(key, "Here is the log");
    assert.equal(await press(), false);
    assert.deepEqual(finishes, []);
    assert.equal(toasts.at(-1), "Not done: send your message first, or clear the box");
    console.log("pass: on a card without Task done + send the notice says to send the message first");
  }
  {
    const { context, key, toasts, finishes, press } = world(null);
    context.ui.composerFiles.delete(key);
    context.ui.drafts.set(key, "Here is the log");
    assert.equal(await press(), false);
    assert.deepEqual(finishes, []);
    assert.equal(toasts.at(-1), "Not done: clear the box first");
    console.log("pass: on a step with no session the notice says to clear the box");
  }
  {
    const { context, key, finishes, press } = world({ session_id: "s1" });
    context.ui.composerFiles.delete(key);
    await press();
    assert.equal(finishes.length, 1, "with no files the closing answer completes the task");
    assert.equal(finishes[0][2], "All good, close it");
    console.log("pass: a closing answer with nothing waiting completes the task");
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
