// Which to-dos the list at the left draws under Busy while an Add is on its way, using the real sidebar.js and
// app.js functions: the same rows as before, found with one search of the list per drawing rather than one per to-do.
// node tests/browser/sidebar_added_state.cjs [static source directory]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const source = (name) => fs.readFileSync(path.join(folder, name), "utf8");
const slice = (text, from, to) => {
  const start = text.indexOf(from), end = text.indexOf(to, start);
  assert.ok(start >= 0 && end > start, `${from} is present`);
  return text.slice(start, end);
};
const sidebar = source("sidebar.js");
const parts = [
  slice(source("app.js"), "function addedItemIn(", "// The new to-do shows at once"),
  slice(sidebar, "// The item's group in the list.", "// When each row in Busy came into it"),
  slice(sidebar, "function freshTodos(", "// After the redraw"),
  slice(sidebar, "function busyHeld(", "\n}\n") + "\n}\n",
];

const now = new Date().toISOString();
const todo = (id, title, extra) => ({ id, key: `todo-${id}`, title, created_at: now, archived: 0, group: "waiting", sessions: [], open_steps: 0, ...extra });

function world(items, addsSent, held) {
  const ui = { addsSent, addsHeld: new Map(held.map((id) => [id, { at: 1, undo() {} }])) };
  const context = vm.createContext({ ui, JUST_ADDED_MS: 30 * 60 * 1000, UNDO_ADD_MS: 6000 });
  for (const part of parts) vm.runInContext(part, context);
  // Counted inside the context: bun leaves a function declared there untouched by an assignment from outside.
  vm.runInContext("var searches = 0; { const search = addedItemIn; addedItemIn = (...args) => { searches++; return search(...args); }; }", context);
  const state = { items };
  return {
    fresh: () => context.freshTodos(state).map((item) => item.id),
    held: () => context.busyHeld(state)?.label ?? null,
    searches: () => vm.runInContext("searches", context),
  };
}

// 300 to-dos wait; the poll already brought the Add's to-do before the server's answer to the Add.
const waiting = Array.from({ length: 300 }, (_, index) => todo(index + 1, `Old ${index + 1}`));
const known = new Set(waiting.map((item) => item.id));
const onItsWay = (title) => ({ added: { id: `local-${title}` }, title, known, at: Date.now() });
const early = world([...waiting, todo(500, "New thing")], [onItsWay("New thing")], [500]);
assert.deepEqual(early.fresh(), [500], "the polled to-do of an Add on its way shows under Busy, the others stay in Waiting");
assert.equal(early.held(), "Undo adding New thing", "Busy's heading holds its Undo");
assert.equal(early.searches(), 2, `one search of the list per drawing step, searched ${early.searches()} times`);
console.log("PASS An Add on its way searches the list once per drawing step, not once per waiting to-do");

// Before the poll brings it, the local to-do shows under its local id; two Adds of the same text each take their own.
const local = { ...todo("local-Same", "Same"), group: "busy" };
const twin = world([...waiting, local, todo(600, "Same"), todo(601, "Same")], [onItsWay("Same"), { ...onItsWay("Same"), added: { id: "local-Same-2" } }], []);
assert.deepEqual(new Set(twin.fresh()), new Set(["local-Same", 600, 601]), "each Add of the same text takes its own to-do");
assert.equal(twin.held(), null);
console.log("PASS Adds of the same text on their way each show one to-do under Busy");

// Once answered, the server's id marks the to-do; one with a session or a step for the user keeps its group.
const answered = world([todo(700, "Done thing"), todo(701, "Asked", { open_steps: 1 }), todo(702, "Running", { sessions: [1], group: "busy" })],
  [{ added: { id: 700 }, title: "Done thing", known, at: Date.now() }, { added: { id: 701 }, title: "Asked", known, at: Date.now() }], []);
assert.deepEqual(new Set(answered.fresh()), new Set([700, 702]),"an answered Add shows under Busy, a to-do waiting on the user stays in Waiting");
assert.equal(answered.searches(), 0, "an answered Add needs no search");
console.log("PASS An answered Add shows under Busy without searching the list");
