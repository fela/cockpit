// How often a choice saved on a page re-reads the board, using the real handlers of the page view (pages.js) and
// Cockpit's page (app.js): one board read for a choice beside a step's card, at once.
// node tests/browser/page_choice_refresh_state.cjs [static source directory]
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
// The layer passes the frame's "changed" on as cockpit:page-changed, and the board refreshes on it.
assert.match(source("page-overlay.js"), /cockpitOverlay === "changed"\) dispatchEvent\(new CustomEvent\("cockpit:page-changed"\)\)/);
assert.match(source("app.js"), /addEventListener\("cockpit:page-changed", \(\) => refresh\(\)\)/);
const frameHandler = slice(source("pages.js"), "// A choice saved on the shown page", 'document.getElementById("pages-find")');
const boardHandler = slice(source("app.js"), "// A choice saved from a page shows on its step's card", "(async () => {");

function world(layer) {
  const timers = new Map();
  let nextTimer = 1, boardReads = 0, frameReads = 0;
  const timer = (callback, ms) => { timers.set(nextTimer, { callback, ms }); return nextTimer++; };
  const clear = (id) => timers.delete(id);
  const frameListeners = {}, boardListeners = {};
  const board = vm.createContext({
    window: { addEventListener: (name, callback) => { boardListeners[name] = callback; } },
    document: { querySelector: (selector) => {
      if (selector === "dialog.page-overlay-beside[open]") return layer === "beside" ? {} : null;
      if (selector === "dialog.page-overlay[open]:not(.page-overlay-beside)") return layer === "full" ? {} : null;
      throw new Error(`unexpected selector ${selector}`);
    } },
    refresh: () => { boardReads++; }, setTimeout: timer, clearTimeout: clear,
  });
  vm.runInContext(boardHandler, board);
  const frame = vm.createContext({
    shown: 3, beside: layer === "beside", choiceNote: null, choiceTimer: null, location: { origin: "https://cockpit.test" },
    addEventListener: (name, callback) => { frameListeners[name] = callback; },
    parent: { postMessage: (message) => { if (message.cockpitOverlay === "changed") boardListeners["cockpit:page-changed"]?.(); } },
    loadState: () => { frameReads++; return Promise.resolve(); }, renderPreview() {}, setTimeout: timer, clearTimeout: clear,
  });
  boardListeners["cockpit:page-changed"] = () => board.refresh();
  vm.runInContext(frameHandler, frame);
  // The save queue tells the frame that showed the page, then Cockpit's page (page-choices.js saveOne).
  const choose = (ok) => {
    const detail = ok ? { pageId: 3, stepId: 7, name: "field", ok } : { pageId: 3, stepId: 7, name: "field", ok, error: "refused" };
    frameListeners["cockpit:choice"]({ detail });
    boardListeners["cockpit:choice-saved"]({ detail });
  };
  const runTimers = () => { for (const [id, { callback, ms }] of [...timers]) if (ms === 1000) { timers.delete(id); callback(); } };
  return { choose, runTimers, boardReads: () => boardReads, frameReads: () => frameReads };
}

const beside = world("beside");
beside.choose(true);
assert.equal(beside.boardReads(), 1, "a choice beside the card shows on it at once");
beside.runTimers();
assert.equal(beside.boardReads(), 1, `one board read serves a choice beside the card, read ${beside.boardReads()}`);
assert.equal(beside.frameReads(), 1, "the page view reads its state once");
console.log("PASS A choice beside a step's card reads the board once, at once");

const refused = world("beside");
refused.choose(false);
assert.equal(refused.boardReads(), 0);
refused.runTimers();
assert.equal(refused.boardReads(), 1, "a refused choice beside the card reads the board after the pause");
console.log("PASS A refused choice beside the card reads the board after the pause");

const alone = world(null);
for (let i = 0; i < 3; i++) alone.choose(true);
assert.equal(alone.boardReads(), 0, "choices with no layer wait for the pause");
alone.runTimers();
assert.equal(alone.boardReads(), 1, "the pause after choosing reads the board once");
console.log("PASS Choices with no layer read the board once after the pause");

const full = world("full");
full.choose(true);
full.runTimers();
assert.equal(full.boardReads(), 0, "a full layer leaves the board until it closes");
console.log("PASS A full layer leaves the board until it closes");
