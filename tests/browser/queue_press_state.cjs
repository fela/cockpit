// The queue the page draws for the user's close, before Cockpit answers (SPEC NEXT-16, RANK-19), with invented steps.
// node tests/browser/queue_press_state.cjs [static source directory]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const text = fs.readFileSync(path.join(folder, "app.js"), "utf8");
function part(from, to) {
  const start = text.indexOf(from), end = text.indexOf(to, start + from.length);
  assert.ok(start >= 0 && end > start, `app.js: missing boundary ${from}`);
  return text.slice(start, end);
}
const context = vm.createContext({ QUEUE_LIMIT: 4, ui: { pending: new Map(), leftAt: new Map(), clockOffset: 0 },
  timerRuns: () => false, hasDraft: () => false });
vm.runInContext(part("function drawn(state)", "function placedOrder(step)"), context);
vm.runInContext(part("function placedOrder(step)", "// The state with the timer stopped"), context);
vm.runInContext(part("function ranked(queue)", "// What each action looks like"), context);
vm.runInContext(part("function withoutStep(state, stepId)", "// Completes the ticked tasks"), context);

const NOW = "2026-01-27T09:00:00Z";
const step = (id, score, fields = {}) => ({ id, score, created_at: "2026-01-26T08:00:00Z", queued_at: null, taken_at: null,
  early: false, snoozed_until: null, expires_at: null, ...fields });
const placed = (id, score, fields = {}) => step(id, score, { queued_at: "2026-01-27T08:00:00Z", ...fields });
const state = (queue, ready) => ({ now: NOW, counts: {}, queue, ready_next: ready, snoozed: [], with_agents: [] });
function afterDone(before, closed) {
  context.ui.pending = new Map([[1, { apply: (shown) => context.withoutStep(shown, closed) }]]);
  const shown = context.drawn(before);
  // Arrays from the page's context: copied, so a deep compare does not trip on their other prototype.
  return JSON.parse(JSON.stringify([shown.queue.map((one) => one.id), shown.ready_next.map((one) => one.id)]));
}

// An older waiting step that ties with the steps listed below the first joins below them.
assert.deepEqual(afterDone(state([placed(1, 52), placed(2, 50), placed(3, 50), placed(4, 50)],
  [step(9, 50, { created_at: "2026-01-20T08:00:00Z" })]), 1), [[2, 3, 4, 9], []], "a tie took the freed place's lead");
// A stronger waiting step (a sweep ran) stays out with the press; a weaker one takes the place.
assert.deepEqual(afterDone(state([placed(1, 90), placed(2, 80), placed(3, 70), placed(4, 60)], [step(8, 85), step(9, 55)]), 1),
  [[2, 3, 4, 9], [8]], "a waiting step led after the press");
// Below the new top, a waiting step scored above a queued one still takes its place with the press (RANK-19).
assert.deepEqual(afterDone(state([placed(1, 90), placed(2, 80), placed(3, 70), placed(4, 60, { queued_at: "2026-01-27T07:00:00Z" })],
  [step(8, 75), step(9, 65)]), 1), [[2, 8, 3, 9], [4]], "the press swapped no stronger step below the top");
console.log("queue_press_state: ok");
