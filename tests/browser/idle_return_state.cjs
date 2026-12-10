"use strict";
// Return without a question clears the veil at once, also when it comes with the stop of a page that slept, and
// Return's toast offers Undo only for time Undo can add back (SPEC TRACK-5).
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
const extract = (name) => {
  const start = source.search(new RegExp(`\\n(?:async )?function ${name}\\(`));
  assert.ok(start >= 0, name);
  return source.slice(start, source.indexOf("\n}", start) + 2);
};
const toasts = [], calls = [], replies = [];
const context = vm.createContext({
  ui: { idle: null, returned: null, back: null },
  ADD_LIMIT: 24 * 3600,
  asksHere: () => false,
  closeIdle() { calls.push("closeIdle"); },
  answerIdle(_away, add, pressed) { calls.push(`answerIdle ${add} ${pressed}`); },
  checkIdle() { calls.push("checkIdle"); },
  durationWords: (seconds) => `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`,
  toast(text, fail, action) { toasts.push({ text, fail, action }); },
  undoReturn() {},
  clearIdleVeil() { calls.push("clearIdleVeil"); },
  isoUtc: (date) => date.toISOString(),
  run: async (_key, task) => task(),
  optimistic: async (_update, send) => send(),
  api(method, url) { calls.push(`${method} ${url}`); return new Promise((resolve) => replies.push(resolve)); },
  noteOwnInput() {},
  render() {},
  settle() {},
  refused: (_text, error) => error,
});
for (const name of ["returnUnasked", "toastLeftOut", "stopIdle"]) vm.runInContext(extract(name), context);

const away = { step_id: 7, item_id: 3, since: "2026-12-01T08:00:00Z" };
context.returnUnasked(away, 0, Date.parse("2026-12-01T10:00:00Z"));
assert.deepEqual(calls, ["closeIdle", "answerIdle false false"]);
console.log("pass: Return without a question clears the veil though no question shows");

(async () => {
  // A page that slept: the input that ends the stretch stops the timer and answers Return in one go.
  calls.length = 0;
  const timer = { step_id: 7, item_id: 3, item_title: "Item", started_at: "2026-12-01T06:00:00Z", seconds: 0 };
  const stopping = context.stopIdle(timer, Date.parse("2026-12-01T08:00:00Z"), 1, true);
  await new Promise(setImmediate);
  assert.equal(JSON.stringify(calls), JSON.stringify(["clearIdleVeil", "POST /api/steps/7/timer/away"]));
  console.log("pass: back after the page slept, the veil goes with the input, before Cockpit replies to the stop");
  replies.shift()({ stopped: true, away: "q2" });
  await new Promise(setImmediate);
  replies.shift()({ answered: true, left_out: 2 * 3600, input_count: 1 });
  await stopping;
  assert.equal(toasts.shift().text, "Left out 2h 0m away");

context.toastLeftOut(away, "q1", 2 * 3600);
assert.equal(toasts[0].text, "Left out 2h 0m away");
assert.equal(toasts[0].action.label, "Undo");
context.toastLeftOut(away, "q1", 24 * 3600);
assert.equal(toasts[1].action.label, "Undo");
console.log("pass: up to a day away, Return's toast offers Undo");

context.toastLeftOut(away, "q1", 30 * 3600);
assert.equal(toasts[2].text, "Left out 30h 0m away, too long to add back");
assert.ok(!toasts[2].action, "no Undo past a day");
console.log("pass: past a day away, Return's toast says it is too long to add back and offers no Undo");
})().catch((error) => { console.error(error); process.exitCode = 1; });
