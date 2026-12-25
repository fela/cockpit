// A step that left the queue while the user held it ("Left your queue") gives way to its task's open step, with its
// draft and staged files (SPEC NEXT-70). Invented data, no browser.
// node tests/browser/left_step_same_task_state.cjs [static source directory]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const source = (file) => fs.readFileSync(path.join(folder, file), "utf8");
function part(file, from, to) {
  const text = source(file), start = text.indexOf(from), end = text.indexOf(to, start + from.length);
  assert.ok(start >= 0 && end > start, `${file}: missing boundary ${from}`);
  return text.slice(start, end);
}
const noop = () => {};

const EXPORT = 11, CONFIRM = 12, OTHER = 13, LATER = 14;
const step = (id, itemId) => ({ id, item_id: itemId, title: `Step ${id}` });
const lists = (extra = {}) => ({ queue: [], ready_next: [], snoozed: [], with_agents: [], closed_recently: { steps: [] }, ...extra });

// The user held the export step at the top of the queue; an agent then closed it.
function world({ drafts = [], files = [], focused = null, selected = null, shownItem = 1 } = {}) {
  let selection = selected;
  const context = vm.createContext({
    ui: { left: new Map(), held: new Map([[EXPORT, { step: step(EXPORT, 1), list: "queue", index: 0 }]]), removedByUser: new Map(),
      drafts: new Map(drafts), composerFiles: new Map(files), expanded: new Set([`step:${EXPORT}`]), choices: new Map(), sent: new Map(), shownItem,
      warningOpen: null, cardAsked: null, next: step(EXPORT, 1) },
    document: { activeElement: focused ? { dataset: { key: focused } } : null },
    STEP_LISTS: ["queue", "ready_next", "snoozed", "with_agents"], REMOVED_MS: 60e3,
    saveDrafts: noop, saveSent: noop, render: noop,
    selectedItem: () => selection, keepSelected: (id) => { selection = id; }, dropSelection: () => { selection = null; },
  });
  context.window = context;
  const run = (text) => vm.runInContext(text, context);
  run(part("app.js", "function hasDraft(stepId)", "// A step that holds words"));
  run(part("app.js", "function keepLeftSteps(state)", "function leftNote(step)"));
  run(part("app.js", "function stagedFiles(key)", "function stageComposerFiles"));
  return { run, context, selection: () => selection };
}
const shownQueue = (w, state) => { w.context.state = state; return Array.from(w.run("withLeft(state.queue, 'queue')"), (one) => one.left ? `left ${one.id}` : one.id); };

const tests = [];
const check = (name, body) => tests.push([name, body]);

check("a closed step stays on the card as left until the user moves on", () => {
  const w = world();
  const state = lists({ queue: [step(OTHER, 2), step(LATER, 3)] });
  w.context.state = state;
  w.run("keepLeftSteps(state)");
  assert.deepEqual(shownQueue(w, state), [`left ${EXPORT}`, OTHER, LATER], "the user does not see that the step left");
});

check("the task's new open step takes the closed step's place on the card, with its draft", () => {
  for (const [where, theirs, expected] of [["ready_next", null, "did that"], ["queue", "Confirm it", "Confirm it\n\ndid that"]]) {
    const w = world({ drafts: [[`msg:step:${EXPORT}`, "did that"], ...(theirs ? [[`msg:step:${CONFIRM}`, theirs]] : [])] });
    w.context.state = lists({ queue: [step(OTHER, 2)] });
    w.run("keepLeftSteps(state)");
    const state = lists({ queue: [step(OTHER, 2)], [where]: [...(where === "queue" ? [step(OTHER, 2)] : []), step(CONFIRM, 1)] });
    w.context.state = state;
    w.run("keepLeftSteps(state)");
    assert.equal(w.run(`ui.left.has(${EXPORT})`), false, `${where}: the closed step stays beside the open one`);
    assert.equal(w.run(`ui.drafts.get("msg:step:${CONFIRM}")`), expected, `${where}: the draft does not reach the open step`);
    assert.equal(w.run(`ui.drafts.has("msg:step:${EXPORT}")`), false);
    assert.equal(w.selection(), 1, `${where}: the card leaves the task`);
  }
});

check("words the user is typing move once they leave the box", () => {
  const w = world({ drafts: [[`msg:step:${EXPORT}`, "did th"]], focused: `msg:step:${EXPORT}` });
  w.context.state = lists({ queue: [step(OTHER, 2)] });
  w.run("keepLeftSteps(state)");
  w.context.state = lists({ queue: [step(OTHER, 2)], ready_next: [step(CONFIRM, 1)] });
  w.run("keepLeftSteps(state)");
  assert.equal(w.run(`ui.left.has(${EXPORT})`), true);
  w.run("document.activeElement = null; keepLeftSteps(state)");
  assert.equal(w.run(`ui.drafts.get("msg:step:${CONFIRM}")`), "did th");
});

check("a card on another task stays there when the closed step gives way", () => {
  const w = world({ drafts: [[`msg:step:${EXPORT}`, "did that"]], selected: 2, shownItem: 2 });
  w.context.state = lists({ queue: [step(OTHER, 2)] });
  w.run("keepLeftSteps(state)");
  w.context.state = lists({ queue: [step(OTHER, 2)], ready_next: [step(CONFIRM, 1)] });
  w.run("keepLeftSteps(state)");
  assert.equal(w.selection(), 2);
  assert.equal(w.run(`ui.left.has(${EXPORT})`), false);
  assert.equal(w.run(`ui.drafts.get("msg:step:${CONFIRM}")`), "did that");
});

check("Send on a closed step that a held-back redraw has not marked as left still finds the open step", () => {
  const w = world({ drafts: [[`msg:step:${EXPORT}`, "yes"]] });
  w.context.state = lists({ queue: [step(OTHER, 2)], ready_next: [step(CONFIRM, 1)] });
  assert.equal(w.run(`giveWayToOpen(state, { id: ${EXPORT}, item_id: 1 })?.id`), CONFIRM);
  assert.equal(w.run(`ui.drafts.get("msg:step:${CONFIRM}")`), "yes");
  assert.equal(w.run(`ui.held.has(${EXPORT})`), false);
});

check("a warning or card the user picked stays on Next up when the closed step gives way", () => {
  for (const picked of ["warningOpen", "cardAsked"]) {
    const w = world({ drafts: [[`msg:step:${EXPORT}`, "did that"]] });
    w.run(`ui.${picked} = "x"`);
    w.context.state = lists({ queue: [step(OTHER, 2)], ready_next: [step(CONFIRM, 1)] });
    w.run("keepLeftSteps(state)");
    assert.equal(w.selection(), null, `${picked}: the task took the card back`);
    assert.equal(w.run(`ui.drafts.get("msg:step:${CONFIRM}")`), "did that");
  }
});

const image = (id) => ({ id, kind: "image" });
const staged = (w, stepId) => Array.from(w.run(`ui.composerFiles.get("msg:step:${stepId}") || []`), (entry) => entry.id);

check("files staged on the closed step move to the open step, after the files already there", () => {
  for (const words of ["did that", ""]) {
    const w = world({ drafts: words ? [[`msg:step:${EXPORT}`, words]] : [],
      files: [[`msg:step:${EXPORT}`, [image("a")]], [`msg:step:${CONFIRM}`, [image("b")]]] });
    w.context.state = lists({ queue: [step(OTHER, 2)] });
    w.run("keepLeftSteps(state)");
    assert.equal(w.run(`ui.left.has(${EXPORT})`), true, `${words || "files only"}: the step with unsent files was forgotten`);
    w.context.state = lists({ queue: [step(OTHER, 2)], ready_next: [step(CONFIRM, 1)] });
    w.run("keepLeftSteps(state)");
    assert.equal(w.run(`ui.left.has(${EXPORT})`), false);
    assert.deepEqual(staged(w, CONFIRM), ["b", "a"], `${words || "files only"}: the files did not reach the open step`);
    assert.equal(w.run(`ui.composerFiles.has("msg:step:${EXPORT}")`), false);
  }
});

check("a step with only files stays kept off Next up and when the user moves on", () => {
  const w = world({ files: [[`msg:step:${EXPORT}`, [image("a")]]] });
  w.run("ui.next = null");
  w.context.state = lists({ queue: [step(OTHER, 2)] });
  w.run("keepLeftSteps(state)");
  assert.equal(w.run(`ui.left.has(${EXPORT})`), true, "a step off Next up with files was forgotten");
  w.run("moveOnFromLeft()");
  assert.equal(w.run(`ui.left.has(${EXPORT})`), true, "moving on dropped the files");
  w.run(`ui.composerFiles.delete("msg:step:${EXPORT}"); moveOnFromLeft()`);
  assert.equal(w.run(`ui.left.has(${EXPORT})`), false);
});

check("a step the user closed elsewhere stays kept while it has files", () => {
  const w = world({ files: [[`msg:step:${EXPORT}`, [image("a")]]] });
  w.context.state = lists({ queue: [step(OTHER, 2)], closed_recently: { steps: [{ id: EXPORT, closed_by: "user" }] } });
  w.run("keepLeftSteps(state)");
  assert.equal(w.run(`ui.left.has(${EXPORT})`), true);
});

check("closing a kept row lets its files go too", () => {
  const w = world({ drafts: [[`msg:step:${EXPORT}`, "did that"]], files: [[`msg:step:${EXPORT}`, [image("a")]]] });
  w.context.state = lists({ queue: [step(OTHER, 2)] });
  w.run("keepLeftSteps(state)");
  w.run(`dropLeft(${EXPORT})`);
  assert.equal(w.run(`ui.composerFiles.has("msg:step:${EXPORT}")`), false);
});

(async () => {
  const failures = [];
  for (const [name, body] of tests) {
    try { await body(); console.log(`PASS ${name}`); }
    catch (error) { failures.push(name); console.error(`FAIL ${name}: ${error.stack}`); }
  }
  assert.deepEqual(failures, []);
})().catch((error) => { console.error(error); process.exitCode = 1; });
